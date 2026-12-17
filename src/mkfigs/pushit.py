# Copyright 2024 ACCESS-NRI and contributors. See the top-level COPYRIGHT file for details.
# SPDX-License-Identifier: Apache-2.0

"""
mkfigs-pushit – check mkfigs.sh results, upload figures and rendered notebooks
to Figshare, copy per-notebook markdown files into the docs tree, update
mkdocs.yml nav, and print the git commands needed to commit everything.

Run interactively on a login node (not via qsub — compute nodes have no
internet access) after mkfigs.sh completes:

    cd /g/data/tm70/cyb561/repos/<paper-repo>/notebooks
    mkfigs-pushit
    mkfigs-pushit --dry-run                  # preview: nothing written or uploaded
    mkfigs-pushit --skip-figshare            # copy files, but skip upload
    mkfigs-pushit --ename MC_25km_...        # override experiment name
    mkfigs-pushit --check-figshare-integrity # verify uploads complete/duplicate-free
    mkfigs-pushit --check-figshare-upload    # verify URLs public, print git commands

Suggested workflow:
  1. mkfigs-pushit                          — upload to Figshare, copy docs files
  2. mkfigs-pushit --check-figshare-integrity — verify complete & duplicate-free
                                                (reads private Figshare state via the
                                                API, so this works BEFORE publishing)
  3. Publish the Figshare article
  4. mkfigs-pushit --check-figshare-upload  — verify URLs, get git commands
                                                (checks public reachability, so this
                                                only makes sense AFTER publishing)

Figshare token: set FIGSHARE_TOKEN env var, or store in ~/.figshare_token.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, date, timezone
from pathlib import Path, PurePosixPath

import yaml

from . import get_mkfigs_version
from ._sources import (
    cff_author_names, check_unique_stems, describe_source, is_external, notebook_path,
    notebook_stem, read_sources, rewrite_page_header, source_link_md,
)
from ._sources import authors_md as cff_authors_md  # update_top_index has an `authors_md` argument
from .configdoc import figshare_upload_and_rewrite, assign_pngs_to_notebooks, FigshareUploader, _md5
from .configdoc import get_docs_url, get_model_name, get_repo_slug, get_repo_url
from ._paths import find_notebooks_dir, find_repo_root
from . import recipes as recipes_mod
from .recipes import read_marker, recipe_stems_in, write_recipe_page


def _check_nci_environment() -> None:
    try:
        import nci_ipynb  # noqa: F401
    except ModuleNotFoundError:
        sys.exit(
            "ERROR: nci_ipynb not found.\n"
            "Please load the conda environment before running this script:\n\n"
            "  module purge\n"
            "  module use /g/data/xp65/public/modules\n"
            "  module load conda/analysis3\n"
        )


# Kept under their old names for existing callers and tests.
_find_notebooks_dir = find_notebooks_dir
_find_repo_root = find_repo_root


def _load_mkfigs_issues_module(notebooks_dir: Path):
    """Import mkfigs_issues.py from the paper repo's notebooks/ dir (or None)."""
    issues_file = notebooks_dir / "mkfigs_issues.py"
    if not issues_file.exists():
        return None
    spec = importlib.util.spec_from_file_location("mkfigs_issues", issues_file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_notebook_issues(notebooks_dir: Path) -> dict[str, str]:
    """Load ISSUES dict from mkfigs_issues.py in the paper repo's notebooks/ dir."""
    return getattr(_load_mkfigs_issues_module(notebooks_dir), "ISSUES", {})


def _load_notebook_categories(notebooks_dir: Path) -> dict[str, list[int | str]]:
    """Load the optional CATEGORIES dict from mkfigs_issues.py.

    CATEGORIES maps a landing-page section heading to a list of GitHub issue
    numbers (int) and/or notebook stems (str). See group_notebooks_by_category.
    Returns {} when absent, in which case the landing page keeps a single
    flat table.
    """
    return getattr(_load_mkfigs_issues_module(notebooks_dir), "CATEGORIES", {})


def _load_recipe_categories(notebooks_dir: Path) -> dict[str, list[str]]:
    """Load the optional RECIPE_CATEGORIES dict from mkfigs_issues.py.

    RECIPE_CATEGORIES maps a sub-heading to a list of recipe stems; the recipes are then shown as
    sub-groups of the "ESMValTool recipes" section and nav group (see group_recipes_by_category).
    Returns {} when absent: one flat recipe table and nav group.
    """
    return getattr(_load_mkfigs_issues_module(notebooks_dir), "RECIPE_CATEGORIES", {})


def _load_categories_source(notebooks_dir: Path) -> str | None:
    """Load the optional CATEGORIES_SOURCE URL (the issue the categories mirror)."""
    return getattr(_load_mkfigs_issues_module(notebooks_dir), "CATEGORIES_SOURCE", None)


def parse_mkfigs_sh() -> tuple[str, str, list[str]]:
    """Parse ENAME, ESMDIR, and notebook list from mkfigs.sh."""
    sh = HERE / "mkfigs.sh"
    if not sh.exists():
        sys.exit(f"ERROR: mkfigs.sh not found in {HERE}")
    text = sh.read_text()

    ename = esmdir = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        m = re.match(r"^ENAME=([^\s#]+)", stripped)
        if m:
            ename = m.group(1)
        m = re.match(r"^ESMDIR=([^\s#]+)", stripped)
        if m:
            esmdir = m.group(1)

    if not ename:
        sys.exit("ERROR: could not find an uncommented ENAME= line in mkfigs.sh")
    if not esmdir:
        sys.exit("ERROR: could not find an uncommented ESMDIR= line in mkfigs.sh")

    # mkfigs.sh templates sometimes write ESMDIR=.../${ENAME}/datastore.json so a
    # new experiment block can be added by just uncommenting an ENAME= line above
    # it. Bash resolves that at run time; this regex parser doesn't, so without
    # this substitution the literal "${ENAME}" (or "$ENAME") ends up in ESMDIR
    # instead of the actual experiment path.
    esmdir = esmdir.replace("${ENAME}", ename).replace("$ENAME", ename)

    return ename, esmdir, parse_notebook_entries(text)


def parse_notebook_entries(text: str) -> list[str]:
    """Return the local and submodule notebook entries in mkfigs.sh."""
    def _array_items(body: str) -> list[str]:
        items = []
        for raw in body.splitlines():
            # Strip inline '# comment' text too (e.g. "SeaIce_Vol  #needs 26.07"),
            # matching how bash itself treats '#' after whitespace in the array.
            stripped = raw.split("#", 1)[0].strip()
            if stripped:
                items.extend(stripped.split())
        return items

    # Find the arrays in the script with its comments removed, as bash reads it: a ')' in a
    # comment (e.g. "# Foo   # needs X (not in this run)") must not end the array early.
    code = "\n".join(re.sub(r"(^|\s)#.*", r"\1", line) for line in text.splitlines())
    arr_match = re.search(r'\barray=\(\s*(.*?)\s*\)', code, re.DOTALL)
    notebooks: list[str] = []
    if arr_match:
        notebooks += _array_items(arr_match.group(1))

    # Notebooks from another repo (e.g. a git submodule): a `<name>_array=(...)` of
    # notebook names, with `<name>_dir=<path from the repo root>` saying where they
    # live. mkfigs.sh passes them on as <dir>/<notebook>; see _sources.py.
    for m in re.finditer(r'^[ \t]*(\w+)_array=\(\s*(.*?)\s*\)', code, re.DOTALL | re.MULTILINE):
        prefix = m.group(1)
        dirs = re.findall(rf'^[ \t]*{prefix}_dir=([^\s#]+)', code, re.MULTILINE)
        if not dirs:
            sys.exit(f"ERROR: mkfigs.sh has {prefix}_array but no {prefix}_dir= line saying where its notebooks are")
        nb_dir = dirs[-1].strip("\"'").rstrip("/")
        notebooks += [f"{nb_dir}/{nb}" for nb in _array_items(m.group(2))]
    return notebooks


HERE = _find_notebooks_dir()
REPO = _find_repo_root(HERE)
DOCS_PAGES = REPO / "documentation" / "docs" / "pages"
MKDOCS_YML = REPO / "documentation" / "mkdocs.yml"


_IDENTITY_VARS = ("MKFIGS_MODEL_NAME", "MKFIGS_REPO_URL", "MKFIGS_DOCS_URL")


def load_model_identity_from_mkfigs_sh(sh: Path | None = None) -> None:
    """Set MKFIGS_MODEL_NAME / MKFIGS_REPO_URL / MKFIGS_DOCS_URL from mkfigs.sh's export lines, unless already set.

    mkfigs.sh only exports them inside the batch job; pushit runs on a login node.
    """
    sh = sh or HERE / "mkfigs.sh"
    if not sh.exists():
        return
    found: dict[str, str] = {}
    for line in sh.read_text().splitlines():
        m = re.match(r'^\s*export\s+(MKFIGS_MODEL_NAME|MKFIGS_REPO_URL|MKFIGS_DOCS_URL)=(?:"([^"]*)"|\'([^\']*)\'|([^\s#]+))', line)
        if m:
            found[m.group(1)] = next(g for g in m.groups()[1:] if g is not None)
    for var in _IDENTITY_VARS:
        if var in found:
            os.environ.setdefault(var, found[var])
# ---------------------------------------------------------------------------
# Author list from CITATION.cff
# ---------------------------------------------------------------------------
def get_authors_md() -> str:
    """Return a markdown attribution string from CITATION.cff, or ''."""
    return cff_authors_md(cff_author_names(REPO / "CITATION.cff"))


# ---------------------------------------------------------------------------
# Run-summary builder (shared between stdout and index.md)
# ---------------------------------------------------------------------------
STATUS_HEADER = "Notebook run success?"
UNCATEGORISED = "Miscellaneous"
# ESMValTool recipes always get their own landing-page section and nav group, after the notebook categories.
RECIPES_CATEGORY = "ESMValTool recipes"
# Sub-group for recipes not listed in RECIPE_CATEGORIES (only used when RECIPE_CATEGORIES is set).
UNCATEGORISED_RECIPES = "Other recipes"
_ISSUE_NUM_RE = re.compile(r"/issues/(\d+)\b")


def group_recipes_by_category(
    recipes: list[str], recipe_categories: dict[str, list[str]] | None, warn: bool = False,
) -> dict[str, list[str]]:
    """Split recipe stems into RECIPE_CATEGORIES sub-groups, in RECIPE_CATEGORIES order.

    A recipe listed under several sub-groups goes to the first. Recipes not listed go to
    UNCATEGORISED_RECIPES (last). Empty sub-groups are dropped. Each group is sorted alphabetically.
    Without RECIPE_CATEGORIES everything is one group named RECIPES_CATEGORY.
    """
    ordered = sorted(recipes, key=str.lower)
    if not recipe_categories:
        return {RECIPES_CATEGORY: ordered} if ordered else {}
    grouped: dict[str, list[str]] = {}
    placed: set[str] = set()
    for cat, stems in recipe_categories.items():
        members = [r for r in ordered if r in stems and r not in placed]
        placed.update(members)
        if members:
            grouped.setdefault(cat, []).extend(members)
    rest = [r for r in ordered if r not in placed]
    if rest:
        if warn:
            for r in rest:
                print(f"[categories] recipe '{r}' is not in RECIPE_CATEGORIES; listing it under "
                      f"'{UNCATEGORISED_RECIPES}'.")
        grouped.setdefault(UNCATEGORISED_RECIPES, []).extend(rest)
    return grouped


def _category_anchor(name: str) -> str:
    """Stable HTML id for a category heading, e.g. 'cat-sea-ice'."""
    return "cat-" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def category_candidates(
    nb: str,
    notebook_issues: dict[str, str],
    categories: dict[str, list[int | str]],
) -> tuple[str | None, list[str]]:
    """Return (pinned_category, issue_matched_categories) for one notebook.

    *pinned_category* is the first category that lists the notebook stem
    itself; *issue_matched_categories* are those listing any issue number
    linked from the notebook's ISSUES entry (``.../issues/<N>``).
    """
    nums = {int(n) for n in _ISSUE_NUM_RE.findall(notebook_issues.get(nb, ""))}
    pinned = next((c for c, m in categories.items() if nb in m), None)
    by_issue = [c for c, m in categories.items() if nums & {x for x in m if isinstance(x, int)}]
    return pinned, by_issue


def group_notebooks_by_category(
    notebooks: list[str],
    notebook_issues: dict[str, str],
    categories: dict[str, list[int | str]],
    warn: bool = False,
) -> dict[str, list[str]]:
    """Put each notebook in exactly one landing-page section.

    A notebook goes to the category that lists its stem; otherwise to the
    first category (in CATEGORIES order) listing one of its issue numbers;
    otherwise to UNCATEGORISED ("Miscellaneous"), which comes last. A
    CATEGORIES entry named "Miscellaneous" can pin notebooks there even when
    their issues match another category. With
    *warn*, notebooks whose issues match several categories, and that are not
    pinned by stem, are reported so the choice can be made explicit.

    Returns an ordered {category: [notebook, ...]} with empty categories
    dropped; notebook order follows *notebooks*.
    """
    grouped = {c: [] for c in categories if c != UNCATEGORISED}
    grouped[UNCATEGORISED] = []
    for nb in notebooks:
        pinned, by_issue = category_candidates(nb, notebook_issues, categories)
        if warn and not pinned and len(by_issue) > 1:
            print(f"[categories] {nb} matches {', '.join(by_issue)}; using '{by_issue[0]}'. "
                  "List its name under one category in CATEGORIES to choose.")
        grouped[pinned or (by_issue[0] if by_issue else UNCATEGORISED)].append(nb)
    return {c: nbs for c, nbs in grouped.items() if nbs}


MKFIGS_REPO_URL = "https://github.com/ACCESS-NRI/access-model-mkfigs"

_VERSION_RE = re.compile(
    r"^(?:"
    r"git\+(?P<hash>[0-9a-f]{7,40})"                       # git+abc1234
    r"|(?P<tag>v?\d[\w.]*?)-\d+-g(?P<dhash>[0-9a-f]{7,40})"  # v0.2.0-3-gabc1234
    r"|[\w.]+\+(?P<phash>[0-9a-f]{7,40})"                   # 0.1.0+abc1234 (pip VCS install)
    r"|(?P<exact>v\d[\w.]*)"                               # v0.2.0 (exact tag)
    r")(?P<dirty>-dirty)?$"
)


def _mkfigs_version_md(version: str) -> str:
    """Render a get_mkfigs_version() string as a Markdown link to GitHub.

    Commits link to /commit/<hash>, exact tags to /tree/<tag>; "-dirty" adds a
    note that local changes were present. Anything unparseable is returned as-is.
    """
    m = _VERSION_RE.match(version)
    if not m:
        return version
    commit = m["hash"] or m["dhash"] or m["phash"]
    target = f"commit/{commit}" if commit else f"tree/{m['exact']}"
    label = version.removesuffix("-dirty")
    link = f"[`{label}`]({MKFIGS_REPO_URL}/{target})"
    return f"{link} (+ local changes)" if m["dirty"] else link


def build_run_summary(
    ename: str,
    esmdir: str,
    ok_nbs: list[str],
    failed_nbs: list[str],
    not_run_nbs: list[str],
    prev_committed_nbs: list[str],
    run_time: datetime,
    notebook_issues: dict[str, str] | None = None,
    existing_run_times: dict[str, str] | None = None,
    mkfigs_version: str = "unknown",
    existing_run_versions: dict[str, str] | None = None,
    categories: dict[str, list[int | str]] | None = None,
    source_cells: dict[str, str] | None = None,
    sources_note: str = "",
    source_header: str = "Source",
    recipes: set[str] | frozenset[str] | None = None,
    recipe_categories: dict[str, list[str]] | None = None,
    last_good_recipes: set[str] | None = None,
) -> tuple[str, str]:
    """Return (plain_text_summary, markdown_summary).

    ``recipes`` (optional) is the subset of the stems that are ESMValTool recipes
    rather than notebooks: they get a "Recipe" link instead of a "Notebook" link,
    and the table headings say "Notebook / recipe" so both kinds read naturally.
    Recipes always get their own "ESMValTool recipes" section (before Miscellaneous), whatever CATEGORIES says.
    ``recipe_categories`` (optional, RECIPE_CATEGORIES in mkfigs_issues.py) splits that section into one
    sub-headed table per sub-group (see group_recipes_by_category).

    ``notebook_issues`` maps notebook stem to a Markdown GitHub issue string,
    loaded from mkfigs_issues.py in the paper repo's notebooks/ directory.

    ``source_cells`` (optional) maps notebook stem to a Markdown "Source" cell;
    when given, the tables get a Source column and ``sources_note`` is shown
    above them. pushit only passes it when some notebooks come from another
    repo (e.g. access-om3-paper-1 run inside access-cm3-paper-1).

    ``categories`` (optional, CATEGORIES in mkfigs_issues.py) splits the
    notebook table into one sub-headed table per category, with a "Jump to"
    line above them. Without it a single flat table is produced.

    Both contain the same information; the markdown version uses a table and
    bullet list suitable for embedding directly in pages/index.md.
    """
    if notebook_issues is None:
        notebook_issues = {}
    ts = run_time.strftime("%Y-%m-%d %H:%M UTC")

    # Plain text for stdout
    rows = (
        [f"  OK                  {nb}" for nb in ok_nbs]
        + [f"  FAILED             {nb}" for nb in failed_nbs]
        + [f"  NOT RUN            {nb}" for nb in not_run_nbs]
        + [f"  PREV COMMITTED     {nb}" for nb in prev_committed_nbs]
    )
    plain = "\n".join([
        f"  Experiment      : {ename}",
        f"  ESMDIR          : {esmdir}",
        f"  Run time        : {ts}",
        f"  OK: {len(ok_nbs)}   FAILED: {len(failed_nbs)}   NOT RUN: {len(not_run_nbs)}   PREV COMMITTED: {len(prev_committed_nbs)}",
        "",
    ] + rows)

    # Markdown for pages/index.md — links included in table so no separate Sections block needed
    exp_dir = f"experiments/{ename}"

    recipes = recipes or frozenset()

    last_good_recipes = last_good_recipes or set()

    def _links(nb: str) -> str:
        if nb in recipes:
            figures, recipe = ("Last successful figures", "Last successful recipe") if nb in last_good_recipes else (
                "Figures", "Recipe"
            )
            return f"[{figures}]({exp_dir}/{nb}.md)&nbsp;·&nbsp;[{recipe}]({exp_dir}/recipes/{nb}.md)"
        return f"[Figures]({exp_dir}/{nb}.md)&nbsp;·&nbsp;[Notebook]({exp_dir}/notebooks/{nb}/)"  # nbsp: keep on one line

    _status: dict[str, tuple[str, str]] = {}   # nb -> (run-success label, links cell)
    for nb in ok_nbs:
        _status[nb] = ("✅ Yes", _links(nb))
    for nb in prev_committed_nbs:
        _status[nb] = ("✅ Yes (earlier run)", _links(nb))
    for nb in failed_nbs:
        _status[nb] = ("❌ No", _links(nb) if nb in last_good_recipes else "")
    for nb in not_run_nbs:
        _status[nb] = ("⏭ Not run", _links(nb) if nb in last_good_recipes else "")
    all_nbs = ok_nbs + prev_committed_nbs + failed_nbs + not_run_nbs
    if categories or recipes:
        # Stable order across runs: alphabetical within each category table.
        all_nbs = sorted(all_nbs, key=str.lower)

    first_col = "Notebook / recipe" if recipes else "Notebook"
    run_col = "Notebooks / recipes run" if recipes else "Notebooks run"

    def _table(nbs: list[str]) -> str:
        if source_cells:
            return (
                f"| {first_col} | {STATUS_HEADER} | {source_header} | GitHub Issue(s) | Links |\n"
                "|---|---|---|---|---|\n"
                + "\n".join(
                    f"| `{nb}` | {_status[nb][0]} | {source_cells.get(nb, '')} "
                    f"| {notebook_issues.get(nb, '')} | {_status[nb][1]} |"
                    for nb in nbs
                )
                + "\n"
            )
        return (
            f"| {first_col} | {STATUS_HEADER} | GitHub Issue(s) | Links |\n"
            "|---|---|---|---|\n"
            + "\n".join(
                f"| `{nb}` | {_status[nb][0]} | {notebook_issues.get(nb, '')} | {_status[nb][1]} |"
                for nb in nbs
            )
            + "\n"
        )

    if categories or recipes:
        notebooks_only = [nb for nb in all_nbs if nb not in recipes]
        grouped = (group_notebooks_by_category(notebooks_only, notebook_issues, categories, warn=True)
                   if categories else ({"Notebooks": notebooks_only} if notebooks_only else {}))
        recipe_rows = [nb for nb in all_nbs if nb in recipes]
        recipe_groups = group_recipes_by_category(recipe_rows, recipe_categories, warn=True)
        if recipe_rows:  # own section, before Miscellaneous
            misc = grouped.pop(UNCATEGORISED, None)
            grouped[RECIPES_CATEGORY] = recipe_rows
            if misc:
                grouped[UNCATEGORISED] = misc
        jump = " · ".join(
            f"[{cat}](#{_category_anchor(cat)}) ({len(nbs)})" for cat, nbs in grouped.items()
        )

        def _section(cat: str, nbs: list[str]) -> str:
            # Avoid Jinja's "{#" comment delimiter when mkdocs-macros renders this Markdown.
            head = f'### {cat} {{id="{_category_anchor(cat)}"}}\n\n'
            if cat == RECIPES_CATEGORY and recipe_categories:
                return head + "\n".join(
                    f'#### {sub} {{id="{_category_anchor("recipes " + sub)}"}}\n\n{_table(rs)}'
                    for sub, rs in recipe_groups.items()
                )
            return head + _table(nbs)

        tables_md = f"**Jump to:** {jump}\n\n" + "\n".join(
            _section(cat, nbs) for cat, nbs in grouped.items()
        )
    else:
        tables_md = _table(all_nbs)
    if source_cells and sources_note:
        tables_md = f"{sources_note}\n\n{tables_md}"

    # Build per-notebook (date, version) lookup then group into table rows.
    _nb_times: dict[str, str] = {nb: ts for nb in ok_nbs}
    _nb_versions: dict[str, str] = {nb: mkfigs_version for nb in ok_nbs}
    for nb in prev_committed_nbs:
        _nb_times[nb] = (existing_run_times or {}).get(nb, "previously committed")
        _nb_versions[nb] = (existing_run_versions or {}).get(nb, "—")

    _by_run: dict[tuple[str, str], list[str]] = {}
    for nb in ok_nbs + prev_committed_nbs:
        _by_run.setdefault((_nb_times[nb], _nb_versions[nb]), []).append(nb)

    run_time_md = (
        f"| Date | {run_col} | access-model-mkfigs |\n"
        "|---|---|---|\n"
        + "\n".join(
            f"| {t} | {', '.join('`' + nb + '`' for nb in sorted(nbs))} | {_mkfigs_version_md(v)} |"
            for (t, v), nbs in sorted(_by_run.items(), reverse=True)
        ) + "\n"
    )

    md = (
        tables_md
        + f"\n- **ESM datastore:** `{esmdir}`\n\n"
        + run_time_md
    )

    return plain, md


# ---------------------------------------------------------------------------
# Figshare token resolution
# ---------------------------------------------------------------------------
def resolve_figshare_token() -> str:
    token = os.environ.get("FIGSHARE_TOKEN", "")
    if token:
        return token
    token_file = Path.home() / ".figshare_token"
    if token_file.exists():
        token = token_file.read_text().strip()
        print(f"[figshare] Loaded token from {token_file}")
    return token


# ---------------------------------------------------------------------------
# Figshare helpers
# ---------------------------------------------------------------------------

def _get_figshare_article_url(mdfol: Path, ename: str) -> str | None:
    """Return the Figshare article URL for this experiment from the manifest, or None."""
    manifest = mdfol / "figshare_manifest.json"
    if not manifest.exists():
        return None
    try:
        data = json.loads(manifest.read_text())
        art_id = data.get(f"article_id_{ename}")
        if art_id:
            return f"https://figshare.com/articles/figure/{art_id}"
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# Figshare upload (per notebook: PNGs + rendered notebook with outputs)
# ---------------------------------------------------------------------------
def upload_figshare_for_notebook(
    mdfol: Path, ofol: Path, ename: str, nb_name: str, token: str, is_recipe: bool = False
) -> str | None:
    """Upload PNGs + the fully rendered notebook for *nb_name* to figshare.

    With *is_recipe* (an ESMValTool recipe, see mkfigs.recipes) there is no rendered
    notebook: only the PNGs are uploaded and the markdown rewritten (the recipe's provenance
    zip goes up separately, see upload_figshare_recipe_zip). Returns None for a recipe.

    The rendered notebook (``<ofol>/<nb_name>_rendered.ipynb``) still has its
    cell outputs intact at this point — mkfigs_run.py strips them only for the
    copy that goes back into ``notebooks/``.  We upload the output-bearing copy
    so ReadTheDocs can download and display it via mkdocs-jupyter without
    needing to re-execute anything on the build server.

    Returns the figshare download URL for the notebook, or None on failure.
    """

    nb_path = ofol / f"{nb_name}_rendered.ipynb"
    if is_recipe:
        nb_path = None
    elif not nb_path.exists():
        print(f"[figshare] WARNING: rendered notebook not found: {nb_path}")
        nb_path = None

    print()
    print("=" * 56)
    print(f"Uploading to Figshare: {nb_name}")
    print(f"  Experiment : {ename}")
    print(f"  Source dir : {mdfol}")
    if nb_path:
        print(f"  Notebook   : {nb_path.name}")
    print("=" * 56)

    try:
        url_map = figshare_upload_and_rewrite(
            mdfol=str(mdfol),
            experiment=ename,
            token=token,
            nb_name=nb_name,
            nb_path=str(nb_path) if nb_path else None,
        )
    except Exception as exc:
        print(f"[figshare] ERROR: upload raised an exception: {exc}")
        return None

    if url_map:
        print("[figshare] Upload summary:")
        for fname, url in sorted(url_map.items()):
            if not fname.startswith("_"):
                print(f"  {fname}")
                print(f"    {url}")
    else:
        print("[figshare] No files uploaded (nothing new or no PNGs found).")

    article_url = _get_figshare_article_url(mdfol, ename)
    if article_url:
        print(f"[figshare] Article: {article_url}")

    return url_map.get("_notebook")


def upload_figshare_recipe_zip(mdfol: Path, ename: str, stem: str, token: str) -> str | None:
    """Upload an ESMValTool recipe's provenance zip (written by mkfigs.ingest) to the experiment's article.

    Returns its download URL, or None if the recipe has no zip or the upload failed.
    """
    info = read_marker(mdfol.parent, stem) or {}
    zpath = mdfol / info["provenance_zip"] if info.get("provenance_zip") else None
    if zpath is None or not zpath.is_file():
        return None
    try:
        url = FigshareUploader(token, ename, str(mdfol)).upload(str(zpath))
    except Exception as exc:
        print(f"[figshare] ERROR: uploading {zpath.name} raised an exception: {exc}")
        return None
    print(f"[figshare] {zpath.name} → {url}")
    return url


# ---------------------------------------------------------------------------
# Figshare URL accessibility check  (--check-figshare-upload mode)
# ---------------------------------------------------------------------------
def _check_figshare_urls(all_urls: dict[str, str]) -> bool:
    """Return True if every Figshare URL responds with HTTP 200/206.

    A 403 means the article has not been published yet.  Uses a Range request
    so the full file is not downloaded.
    """
    import urllib.request
    import urllib.error

    all_ok = True
    for label, url in all_urls.items():
        try:
            req = urllib.request.Request(url, headers={"Range": "bytes=0-99"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                ok = resp.status in (200, 206)
        except urllib.error.HTTPError as exc:
            ok = exc.code in (200, 206)
        except Exception:
            ok = False
        mark = "✓" if ok else "✗  NOT ACCESSIBLE"
        print(f"  {mark}  {label}")
        if not ok:
            all_ok = False
    return all_ok


def _git_lines(*args: str) -> list[str]:
    """Run git in REPO and return its stdout lines; [] if git fails or is unavailable."""
    try:
        r = subprocess.run(
            ["git", "-C", str(REPO), *args], capture_output=True, text=True,
            timeout=60, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return r.stdout.splitlines() if r.returncode == 0 else []


def _render_tags(ename: str) -> list[str]:
    """Earlier render tags ``<ename>-YYYY.MM.NNN``, local and on origin, oldest first."""
    found = set(_git_lines("tag", "-l", f"{ename}-*"))
    for line in _git_lines("ls-remote", "--tags", "origin", f"refs/tags/{ename}-*"):
        found.add(line.split("refs/tags/", 1)[-1].removesuffix("^{}"))
    pattern = re.compile(re.escape(ename) + r"-\d{4}\.\d{2}\.\d{3}")
    return sorted(t for t in found if pattern.fullmatch(t))


def _next_render_tag(ename: str, today: date, existing: list[str]) -> str:
    """``<ename>-YYYY.MM.NNN`` with NNN one more than this month's highest, else 000."""
    prefix = f"{ename}-{today.strftime('%Y.%m')}."
    serials = [int(t[len(prefix):]) for t in existing if t.startswith(prefix)]
    return f"{prefix}{max(serials) + 1 if serials else 0:03d}"


# Paper repos already name ordinary branches after runs (e.g. cm3-run-27-07-2026),
# so the prefix keeps render branches from colliding with people's work.
RENDER_BRANCH_PREFIX = "eval-"


def render_branch(ename: str) -> str:
    """Branch that holds an experiment's render commits and tags."""
    return f"{RENDER_BRANCH_PREFIX}{ename}"


def load_sources(mdfol: Path, urls_json: Path) -> dict[str, dict[str, str]]:
    """Where each notebook came from: `_sources` saved in notebooks_urls.json, updated by this run's mkmd/sources/."""
    saved: dict[str, dict[str, str]] = {}
    if urls_json.exists():
        try:
            saved = json.loads(urls_json.read_text()).get("_sources", {})
        except Exception:
            pass
    return {**saved, **read_sources(mdfol)}


def as_run_path(nb: str, sources: dict[str, dict[str, str]]) -> Path:
    """Where pushit puts a notebook as it was run (outputs stripped), for the render commit.

    A notebook of this repo goes back over its own file, as before. A notebook
    from another repo (a submodule, see _sources.py) must not be written into
    that repo, so it goes to <mkfigs.sh dir>/<its repo name>/<nb>.ipynb, e.g.
    notebooks/polished-python/access-om3-paper-1/SST.ipynb.
    """
    info = sources.get(nb)
    if info:
        return HERE / (info.get("repo") or "external") / f"{nb}.ipynb"
    return HERE / f"{nb}.ipynb"


def build_source_cells(
    ename: str, notebooks: list[str], sources: dict[str, dict[str, str]], linked: set[str],
) -> dict[str, str]:
    """Landing-page "Source" cell per notebook, or {} when every notebook is this repo's own.

    This repo's notebooks show the repo name; others show their repo @ the commit
    that ran, linked to that notebook upstream. Notebooks in *linked* (those with
    a render to commit) also link to their as-run copy on the eval-<ENAME> branch.
    """
    if not any(nb in sources for nb in notebooks):
        return {}
    repo_url = get_repo_url()
    own = f"`{repo_url.rstrip('/').rsplit('/', 1)[-1]}`"
    cells = {}
    for nb in notebooks:
        as_run = f"{repo_url}/blob/{render_branch(ename)}/{as_run_path(nb, sources).relative_to(REPO)}"
        if nb in sources:
            cell = source_link_md(sources[nb])
            if nb in linked:
                cell += f"&nbsp;·&nbsp;[as&nbsp;run]({as_run})"
        else:
            cell = f"{own}: [as&nbsp;run]({as_run})" if nb in linked else own
        cells[nb] = cell
    return cells


def sources_note(sources: dict[str, dict[str, str]]) -> str:
    """One line above the run-summary tables explaining the Source column."""
    repos = sorted({info.get("repo") or "external" for info in sources.values()})
    names = ", ".join(f"`{r}`" for r in repos)
    return (
        f"**Source:** notebooks from {names} are run from a git submodule of this repository"
        " against this experiment; the first link is the notebook upstream at the commit that ran,"
        " *as run* is the copy (outputs stripped) committed with this render."
        " Other notebooks are this repository's own."
    )


def source_header(sources: dict[str, dict[str, str]]) -> str:
    """Landing-page Source column heading, e.g. 'Source (access-om3-paper-1: upstream · as run)'."""
    return "Source (repo: @commit&nbsp;·&nbsp;as&nbsp;run)"


def as_run_url(ename: str, nb: str, sources: dict[str, dict[str, str]]) -> str:
    """GitHub link to a notebook's as-run copy on the eval-<ENAME> branch."""
    return f"{get_repo_url()}/blob/{render_branch(ename)}/{as_run_path(nb, sources).relative_to(REPO)}"


def sources_preamble(ename: str, sources: dict[str, dict[str, str]]) -> str:
    """Landing-page intro sentences on notebooks run from submodules ('' if none)."""
    if not sources:
        return ""
    repo_url = get_repo_url()
    own = repo_url.rstrip("/").rsplit("/", 1)[-1]
    by_repo: dict[str, dict[str, str]] = {}
    for info in sources.values():
        by_repo.setdefault(info.get("repo") or "external", info)
    branch = render_branch(ename)
    parts = []
    for repo, info in sorted(by_repo.items()):
        where = f" (`{info['submodule']}`)" if info.get("submodule") else ""
        as_run_dir = as_run_path("x", {"x": info}).parent.relative_to(REPO)
        parts.append(
            f"`{repo}` is a git submodule of `{own}`{where}; the {repo} notebooks exactly as run"
            f" for **{ename}** (outputs stripped) are committed on the"
            f" [`{branch}`]({repo_url}/tree/{branch}/{as_run_dir}) branch in `{as_run_dir}/`."
        )
    return " ".join(parts)


def _branch_exists(branch: str) -> bool:
    """True if ``branch`` exists locally or on origin."""
    return bool(
        _git_lines("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        or _git_lines("ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    )


def rtd_version_url(tag: str) -> str:
    """ReadTheDocs URL of the site built from ``tag``.

    RTD makes the version slug by lowercasing the tag and dropping every
    character outside ``a-z0-9._-`` (``MC_25km_jra_iaf+wombatlite-...-2026.07.000``
    becomes ``mc_25km_jra_iafwombatlite-...-2026.07.000``). The paper-repo RTD
    projects use "multiple versions without translations", so there is no
    ``/en/`` before the slug.
    """
    return f"{get_docs_url()}{re.sub(r'[^a-z0-9._-]', '', tag.lower())}/"


_FIGSHARE_FILE_URL = re.compile(r"https://ndownloader\.figshare\.com/files/\d+")


def _recipe_page_pairs(experiment_docs_dir: Path):
    for recipe_page in sorted((experiment_docs_dir / "recipes").glob("*.md")):
        yield recipe_page.stem, experiment_docs_dir / recipe_page.name, recipe_page


def _figure_links(page: Path) -> list[str]:
    """Extract the image targets written by MkmdWriter, excluding URLs in captions."""
    return re.findall(r"^!\[.*\]\(([^)\n]+)\)", page.read_text(), re.MULTILINE)


def _recipe_links_for_checks(exp_dir: Path, ofol: Path) -> tuple[dict[str, list[str]], list[str]]:
    """Check both generated pages, including earlier runs whose markers are gone."""
    counts = {}
    for stem in recipe_stems_in(ofol):
        info = read_marker(ofol, stem)
        if recipes_mod.marker_status(info) == recipes_mod.PASSED and info.get("n_plots"):
            counts[stem] = info["n_plots"]

    stems = set(counts)
    stems.update(page.stem for page in (exp_dir / "recipes").glob("*.md"))
    index = exp_dir.parent.parent / "index.md"
    if index.is_file():
        # The landing page also identifies recipes whose details page has disappeared.
        pattern = r"\]\(experiments/" + re.escape(exp_dir.name) + r"/recipes/([^/\n]+?)\.md\)"
        stems.update(re.findall(pattern, index.read_text()))

    links = {}
    errors = []
    for stem in sorted(stems):
        figures = exp_dir / f"{stem}.md"
        details = exp_dir / "recipes" / f"{stem}.md"
        missing = [str(page.relative_to(exp_dir)) for page in (figures, details) if not page.is_file()]
        if missing:
            errors.append(f"Incomplete recipe {stem}: missing {', '.join(missing)}")
            continue

        # Only links generated by mkfigs count, not citations in the filled YAML.
        images = _figure_links(figures)
        header = details.read_text().split("\n## Recipe\n", 1)[0]
        recorded = re.search(r"^\| Plots \| (\d+) \|$", header, re.MULTILINE)
        expected = counts.get(stem, int(recorded.group(1)) if recorded else len(images))
        if not images or len(images) != expected:
            errors.append(f"Incomplete recipe {stem}: expected {expected} plot links, found {len(images)}")
        archive = re.search(r"^\*\*Provenance:\*\* \[[^]\n]+\]\(([^)\n]+)\)", header, re.MULTILINE)
        if not archive:
            errors.append(f"Incomplete recipe {stem}: missing provenance ZIP link")
            continue
        links[stem] = [*images, archive.group(1)]
        for url in links[stem]:
            if not _FIGSHARE_FILE_URL.fullmatch(url):
                errors.append(f"Incomplete recipe {stem}: expected a Figshare link for {url}")
    return links, errors


def check_figshare_upload_mode(ename: str) -> None:
    """--check-figshare-upload: verify all Figshare URLs then print git commands.

    Run this after publishing the Figshare article.  Reads notebook URLs from
    notebooks_urls.json and image URLs embedded in the per-notebook .md files,
    checks every URL is publicly accessible, and only then prints the full git
    commit/tag/push commands needed to finish the workflow. The commit and tag
    go on the experiment's ``eval-<ename>`` branch, never on main.
    """
    experiment_docs_dir = DOCS_PAGES / "experiments" / ename
    all_urls: dict[str, str] = {}
    seen: set[str] = set()

    def _add(label: str, url: str) -> None:
        if url not in seen:
            seen.add(url)
            all_urls[label] = url

    urls_json = experiment_docs_dir / "notebooks_urls.json"
    if urls_json.exists():
        for nb_name, url in json.loads(urls_json.read_text()).items():
            if not nb_name.startswith("_"):
                _add(f"notebook  {nb_name}", url)
    else:
        print(f"WARNING: {urls_json} not found — run mkfigs-pushit first.")

    ofol = HERE / f"mkfigs_output_{ename}"
    recipe_links, errors = _recipe_links_for_checks(experiment_docs_dir, ofol)
    if errors:
        for error in errors:
            print(error)
        sys.exit(1)
    for stem, links in recipe_links.items():
        for url in links:
            _add(f"recipe    {stem}/{url.rsplit('/', 1)[-1]}", url)

    for md_file in sorted(experiment_docs_dir.glob("*.md")):
        if md_file.stem in recipe_links:
            continue
        for url in _FIGSHARE_FILE_URL.findall(md_file.read_text()):
            file_id = url.rsplit("/", 1)[-1]
            _add(f"image     {md_file.stem}/{file_id}", url)

    if not all_urls:
        print("No Figshare URLs found. Run mkfigs-pushit first.")
        sys.exit(1)

    print(f"\nChecking {len(all_urls)} Figshare URL(s) for {ename}...\n")
    all_ok = _check_figshare_urls(all_urls)

    if not all_ok:
        print("\n*** Some URLs are not accessible — is the Figshare article published? ***")
        print("Publish it, then re-run:")
        print(f"  mkfigs-pushit --check-figshare-upload --ename {ename}")
        sys.exit(1)

    print("\nAll Figshare URLs are publicly accessible.\n")

    # Reconstruct the git commands.
    _, esmdir, notebooks = parse_mkfigs_sh()
    notebooks = [notebook_stem(nb) for nb in notebooks]
    sources = load_sources(ofol / "mkmd", urls_json)
    ok_nbs = [
        nb for nb in notebooks
        if (ofol / f"{nb}_rendered.ipynb").exists()
        and (experiment_docs_dir / f"{nb}.md").exists()
    ]

    # A re-render of an already-published experiment gets the next serial
    # (…000 → …001) rather than clashing with the existing tag.
    prev_tags = _render_tags(ename)
    tag = _next_render_tag(ename, date.today(), prev_tags)
    urls_json_rel = f"documentation/docs/pages/experiments/{ename}/notebooks_urls.json"
    if prev_tags:
        # Cross-check that mkfigs.restore was run: without it, notebooks from the
        # last published render would silently drop out of the new one.
        prev = prev_tags[-1]
        try:
            prev_nbs = json.loads("\n".join(_git_lines("show", f"{prev}:{urls_json_rel}")) or "{}")
        except json.JSONDecodeError:
            prev_nbs = {}
        now_nbs = json.loads(urls_json.read_text()) if urls_json.exists() else {}
        missing = sorted(nb for nb in prev_nbs if not nb.startswith("_") and nb not in now_nbs)
        print(f"Experiment already published as {prev}; this render will be tagged {tag}.")
        if missing:
            print(f"\n*** WARNING: {len(missing)} notebook(s) in {prev} are missing from this render:")
            for nb in missing:
                print(f"      {nb}")
            print("    Did you start from that tag and run `python3 -m mkfigs.restore` before qsub?")
            print("    If not, they will disappear from the new site. ***\n")
    branch = render_branch(ename)
    branch_cmd = f"git switch {branch}" if _branch_exists(branch) else f"git switch -c {branch}"

    rtd_url  = rtd_version_url(tag)
    tag_msg  = f"Evaluation figures for {ename}. Rendered site (after RTD builds tag): {rtd_url}"

    # Relative to REPO: notebooks/<nb>.ipynb for access-om3-paper-1,
    # notebooks/polished-python/<nb>.ipynb for access-cm3-paper-1, and
    # notebooks/polished-python/<repo>/<nb>.ipynb for a submodule's notebook.
    added_files = [str(as_run_path(nb, sources).relative_to(REPO)) for nb in ok_nbs]
    added_files += [
        str((experiment_docs_dir / f"{nb}.md").relative_to(REPO))
        for nb in ok_nbs
        if (experiment_docs_dir / f"{nb}.md").exists()
    ]
    # ESMValTool recipes (mkfigs.ingest): their figure page and recipe page (no notebook to add).
    for rec in recipe_stems_in(ofol):
        for page in (experiment_docs_dir / f"{rec}.md", experiment_docs_dir / "recipes" / f"{rec}.md"):
            if page.exists():
                added_files.append(str(page.relative_to(REPO)))
    statuses_path = experiment_docs_dir / recipes_mod.STATUS_FILE
    if statuses_path.is_file():
        added_files.append(str(statuses_path.relative_to(REPO)))
    added_files += [
        urls_json_rel,
        "documentation/docs/pages/index.md",
        "documentation/mkdocs.yml",
        ".readthedocs.yaml",
    ]

    # The commit goes on an eval-<ename> branch, not main: it
    # contains the papermill-modified notebooks, which break interactive use and
    # cause merge conflicts if they land on main (access-model-mkfigs#8).
    print("Run the following to commit, tag, and push:\n")
    print(f"  cd {REPO}")
    print(f"  {branch_cmd}")
    print(f"  git add {' '.join(added_files)}")
    print( "  #")
    print(f"  #  Recommended that you -- git add {(HERE / 'mkfigs.sh').relative_to(REPO)} too")
    print( "  #")
    print(f'  git commit -m "docs: render evaluation figures for {ename}"')
    print(f"  git tag -a {tag} -m '{tag_msg}'")
    print(f"  git push -u origin {branch}")
    print(f"  git push origin {tag}")
    print( "  git switch main    # puts the un-rendered notebooks back in your working tree")
    print( "\n  Horray!")
    print()


def _classify_duplicates(entries: list[dict], local_md5: str):
    """Given 2+ remote file entries sharing one name, decide what's safe
    to clean up automatically. Ported from the standalone verify_uploads.py
    checker developed alongside this mode -- see that script's history for
    how each case was found against real accounts.

    Returns (action, ids_to_delete, note):
      "delete_stubs"       -- broken/incomplete entries alongside a
                               genuine complete copy. Safe regardless of
                               content -- Figshare's own UI text confirms
                               unsuccessful uploads never appear publicly.
      "delete_older_dupes" -- 2+ complete entries, identical to each
                               other AND to local_md5. Keeps the newest
                               (highest id -- files expose no timestamp).
      "stale_duplicates"   -- complete entries agree with each other but
                               NOT with the current local file. Flagged
                               only -- which copy (if any) should survive
                               isn't this function's call.
      "conflicting"        -- complete entries disagree with EACH OTHER.
                               Flagged only, needs manual review.
      (None, [], "")       -- nothing to do.
    """
    if len(entries) < 2:
        return (None, [], "")

    complete = [e for e in entries if e.get("status") == "available" and e.get("computed_md5")]
    stubs = [e for e in entries if e not in complete]

    if complete and stubs:
        return ("delete_stubs", [e["id"] for e in stubs],
                f"{len(stubs)} broken/incomplete entr{'y' if len(stubs) == 1 else 'ies'} "
                f"alongside {len(complete)} working cop{'y' if len(complete) == 1 else 'ies'}")

    if len(complete) >= 2:
        md5s = {e["computed_md5"] for e in complete}
        if len(md5s) == 1:
            shared_md5 = next(iter(md5s))
            if shared_md5 == local_md5:
                newest = max(complete, key=lambda e: e["id"])
                older = [e["id"] for e in complete if e["id"] != newest["id"]]
                return ("delete_older_dupes", older,
                        f"{len(complete)} identical complete copies, matches local file "
                        f"-- keeping newest (id {newest['id']})")
            return ("stale_duplicates", [],
                    f"{len(complete)} identical complete copies, but content does NOT "
                    f"match the current local file -- needs manual review")
        return ("conflicting", [],
                f"{len(complete)} complete copies with DIFFERING content "
                f"({len(md5s)} distinct md5s) -- needs manual review")

    return (None, [], "")


def check_figshare_integrity_mode(
    ename: str, fix_duplicates: bool = False, *, dry_run: bool = False
) -> None:
    """--check-figshare-integrity: verify uploads are complete and
    duplicate-free, BEFORE publishing.

    Complements check_figshare_upload_mode rather than replacing it:
    that one only makes sense AFTER publishing, since it checks whether
    the public ndownloader URLs resolve -- structurally unable to catch
    a duplicate file entry whose broken sibling never appears publicly
    in the first place (a good copy under the same name resolves fine,
    hiding a real problem). This mode instead reads Figshare's private
    account state directly via the authenticated API, so it works on a
    draft article, and checks the actual thing that matters: does
    computed_md5 for this file, if any complete entry exists at all,
    match what's on disk right now.

    Suggested workflow:
      1. mkfigs-pushit
      2. mkfigs-pushit --check-figshare-integrity   -- this, BEFORE publishing
      3. Publish the Figshare article
      4. mkfigs-pushit --check-figshare-upload       -- unchanged, AFTER publishing
    """
    token = resolve_figshare_token()
    if not token:
        print("No Figshare token found -- set FIGSHARE_TOKEN or store in ~/.figshare_token")
        sys.exit(1)

    ofol = HERE / f"mkfigs_output_{ename}"
    mdfol = ofol / "mkmd"
    if not ofol.exists():
        print(f"No output folder found: {ofol}. Run mkfigs-pushit first.")
        sys.exit(1)

    uploader = FigshareUploader(token, ename, str(mdfol))

    # Find the article by exact title match against a full paginated
    # listing -- deliberately NOT uploader._get_or_create_article(). That
    # method (a) is vulnerable to the same '+'/'-' query-parsing issue as
    # the search endpoint for titles containing those characters (most
    # experiment names here do), and (b) will silently CREATE a new
    # article if it doesn't find a match, which is the wrong behaviour
    # for a verification pass that should never have side effects by
    # default.
    all_articles = uploader._list_all_articles_paginated()
    title = uploader.article_title
    matches = [a for a in all_articles if a.get("title") == title]

    if not matches:
        print(f"NO ARTICLE -- '{title}' not found on Figshare. Run mkfigs-pushit first.")
        sys.exit(1)
    if len(matches) > 1:
        print(f"*** WARNING: {len(matches)} articles share this title -- "
              f"needs manual cleanup on Figshare ***")
        for a in matches:
            print(f"    id {a['id']}")
    article_id = matches[0]["id"]

    # Same "should exist on Figshare" gate pushit.py's own main loop uses:
    # a rendered.ipynb existing on disk does NOT mean the notebook
    # succeeded (nbconvert/papermill can leave one behind after an
    # error) -- only count it if it also produced PNGs or markdown.
    _, _esmdir, entries = parse_mkfigs_sh()
    notebooks = [notebook_stem(entry) for entry in entries]
    recipes = recipe_stems_in(ofol)
    pngs_by_nb = assign_pngs_to_notebooks(mdfol, notebooks + recipes)
    local_names: dict[str, str] = {}  # filename -> local md5
    for nb in notebooks:
        rendered = ofol / f"{nb}_rendered.ipynb"
        pngs = pngs_by_nb.get(nb, [])
        nb_md = mdfol / f"{nb}.md"
        if not rendered.exists() or (not pngs and not nb_md.exists()):
            continue
        local_names[rendered.name] = _md5(rendered)
        for png_name in pngs:
            local_names[png_name] = _md5(mdfol / png_name)

    checked_recipes = set()
    missing_local = []
    for stem in recipes:
        info = read_marker(ofol, stem)
        if recipes_mod.marker_status(info) != recipes_mod.PASSED:
            continue
        pngs = pngs_by_nb.get(stem, [])
        n_plots = info.get("n_plots", len(pngs))
        if not pngs and not n_plots:
            continue
        checked_recipes.add(stem)
        if len(pngs) != n_plots:
            missing_local.append(f"{stem}: expected {n_plots} PNGs, found {len(pngs)}")
        zip_name = info.get("provenance_zip") or recipes_mod.provenance_zip_name(stem)
        if (mdfol / zip_name).is_file():
            local_names[zip_name] = _md5(mdfol / zip_name)
        else:
            missing_local.append(zip_name)
        for fname in pngs:
            local_names[fname] = _md5(mdfol / fname)

    # A recipe that was not republished can still have a last successful result
    # linked from its docs. Match those retained files by ID for this article.
    exp_dir = DOCS_PAGES / "experiments" / ename
    recipe_links, errors = _recipe_links_for_checks(exp_dir, ofol)
    missing_local.extend(errors)
    retained_ids = {
        url.rsplit("/", 1)[-1] for stem, links in recipe_links.items()
        if stem not in checked_recipes for url in links if _FIGSHARE_FILE_URL.fullmatch(url)
    }

    # Recipe updates can reuse notebook pages without regenerating their PNGs.
    # Only retain IDs referenced by that experiment's saved notebook and page.
    manifest = exp_dir / "notebooks_urls.json"
    if manifest.is_file() and (recipes or recipe_links or (exp_dir / recipes_mod.STATUS_FILE).is_file()):
        saved = json.loads(manifest.read_text())
        for nb, url in saved.items():
            page = exp_dir / f"{nb}.md"
            if nb.startswith("_") or pngs_by_nb.get(nb) or not page.is_file():
                continue
            if not isinstance(url, str) or not _FIGSHARE_FILE_URL.fullmatch(url):
                continue
            if f"{nb}_rendered.ipynb" not in local_names:
                retained_ids.add(url.rsplit("/", 1)[-1])
            for link in _figure_links(page):
                if _FIGSHARE_FILE_URL.fullmatch(link):
                    retained_ids.add(link.rsplit("/", 1)[-1])

    if not local_names and not retained_ids and not missing_local:
        print(f"No successfully-rendered notebooks or recipes found for {ename} -- nothing to check.")
        return

    raw_files = uploader._list_remote_files(article_id)
    by_name: dict[str, list[dict]] = {}
    for f in raw_files:
        by_name.setdefault(f["name"], []).append(f)

    print(f"\nChecking {len(local_names) + len(retained_ids)} file(s) for {ename} against article {article_id}...\n")

    missing, pending, mismatch = [], [], []
    for fname, local_md5 in sorted(local_names.items()):
        entries = by_name.get(fname, [])
        if not entries:
            missing.append(fname)
            continue
        if any(e.get("computed_md5") == local_md5 for e in entries):
            continue  # OK
        if any(e.get("computed_md5") for e in entries):
            mismatch.append(fname)
        else:
            pending.append(fname)

    available_ids = {str(f["id"]) for f in raw_files if f.get("status") == "available"}
    missing.extend(f"Figshare file id {fid} linked from a retained result" for fid in sorted(retained_ids - available_ids))
    extra = sorted({
        f["name"] for f in raw_files if f["name"] not in local_names and str(f["id"]) not in retained_ids
    })

    dup_report = []
    for fname, local_md5 in sorted(local_names.items()):
        entries = by_name.get(fname, [])
        action, ids, note = _classify_duplicates(entries, local_md5)
        if action is None:
            continue
        dup_report.append((fname, action, ids, note))

    for name in missing_local:
        print(f"  MISSING LOCAL  {name}")
    for label, names in (("MISSING", missing), ("PENDING", pending), ("MISMATCH", mismatch)):
        for n in names:
            print(f"  {label:9s} {n}")
    for n in extra:
        print(f"  EXTRA     {n}  (on Figshare, no local file with this name)")
    for fname, action, ids, note in dup_report:
        tag = {"delete_stubs": "DUP-STUB", "delete_older_dupes": "DUP-OLD ",
               "stale_duplicates": "DUP-STALE", "conflicting": "DUP-CONFLICT"}[action]
        print(f"  {tag:12s} {fname}  ({note})")
        if action in ("delete_stubs", "delete_older_dupes"):
            for file_id in ids:
                if fix_duplicates and not dry_run:
                    uploader._delete_remote_file(article_id, file_id)
                else:
                    detail = "dry run" if dry_run else "pass --fix-duplicates to actually delete"
                    print(f"               -> would delete id {file_id} ({detail})")

    problems = missing_local or missing or pending or mismatch or extra or dup_report
    if problems:
        print(f"\n{ename} is NOT ready to publish -- see issues above.")
        sys.exit(1)
    print(f"\n{ename}: all {len(local_names) + len(retained_ids)} file(s) present and correct, "
          f"no duplicates. Safe to publish.")


# ---------------------------------------------------------------------------
# mkdocs.yml helpers
# ---------------------------------------------------------------------------

class _YamlPythonTag:
    """Preserves !!python/name: (and similar) tags through a load→dump round-trip.

    yaml.SafeLoader strips these tags; we capture them as this placeholder so
    that _save_mkdocs_yml can re-emit the original !!python/name:... form.
    Without this, tags like !!python/name:material.extensions.emoji.twemoji
    silently become '' and break pymdownx.emoji at build time.
    """
    def __init__(self, tag: str, value: str) -> None:
        self.tag = tag    # full canonical tag, e.g. tag:yaml.org,2002:python/name:foo
        self.value = value


def _load_mkdocs_yml() -> dict:
    # mkdocs.yml uses:
    #   !ENV [VAR, default]          – resolve to env var value or default
    #   !!python/name:some.module    – preserve as _YamlPythonTag (re-emitted on save)
    def _tag_constructor(loader, tag, node):
        import os as _os
        # Preserve !!python/name: and similar Python-object tags so _save_mkdocs_yml
        # can emit them back unchanged (otherwise they silently become '').
        if "python/" in tag:
            scalar = loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode) else ""
            return _YamlPythonTag(tag, scalar)
        # !ENV scalar or !ENV [VAR, default] sequence
        if isinstance(node, yaml.ScalarNode):
            return _os.environ.get(loader.construct_scalar(node), "")
        items = loader.construct_sequence(node)
        var = items[0] if items else ""
        default = items[1] if len(items) > 1 else ""
        return _os.environ.get(str(var), str(default))

    class _PermissiveLoader(yaml.SafeLoader):
        pass
    _PermissiveLoader.add_multi_constructor("", _tag_constructor)
    with open(MKDOCS_YML) as f:
        return yaml.load(f, Loader=_PermissiveLoader)


def _save_mkdocs_yml(data: dict) -> None:
    """Surgically replace only the nav: block in mkdocs.yml.

    A full PyYAML round-trip strips all comments and resolves special tags
    like !ENV (e.g. !ENV [SITE_URL, "..."] becomes a plain string),
    permanently altering the file.  We serialise only the nav list and
    splice it back into the original text so everything else is preserved.

    Note: if _ensure_mkdocs_jupyter_plugin made a change to data["plugins"],
    that change is NOT written by this function.  The plugin is expected to
    already be present in mkdocs.yml; add it manually if starting fresh.
    """
    nav_yaml = yaml.dump(
        {"nav": data["nav"]},
        Dumper=yaml.SafeDumper,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )
    original = MKDOCS_YML.read_text()
    # Match the nav: block — "nav:" followed by all indented/dash/blank lines.
    nav_re = re.compile(r'^nav:\n(?:[ \t-][^\n]*\n|\n)*', re.MULTILINE)
    m = nav_re.search(original)
    if m:
        tail = original[m.end():]
        sep = '' if tail.startswith('\n') else '\n'
        MKDOCS_YML.write_text(original[:m.start()] + nav_yaml + sep + tail)
    else:
        MKDOCS_YML.write_text(original.rstrip('\n') + '\n\n' + nav_yaml)


def _ensure_mkdocs_jupyter_plugin(data: dict) -> dict:
    """Add mkdocs-jupyter to the plugins list if not already present."""
    plugins = data.get("plugins", [])
    has_jupyter = any(
        (isinstance(p, str) and p == "mkdocs-jupyter")
        or (isinstance(p, dict) and "mkdocs-jupyter" in p)
        for p in plugins
    )
    if not has_jupyter:
        plugins.append({
            "mkdocs-jupyter": {
                "execute": False,         # use pre-rendered outputs; don't re-run
                "include_source": True,   # show source code alongside outputs
                "ignore_h1_titles": True,
                # PurePath.match checks abs_src_path, so leading path components
                # like "pages/experiments/" fail on absolute paths in Python 3.12.
                "include": ["**/*.ipynb"],
            }
        })
        data["plugins"] = plugins
        print("[mkdocs] Added mkdocs-jupyter plugin config")
    return data


def update_mkdocs_nav(
    ename: str,
    ok_nbs: list[str],
    dry_run: bool = False,
    recipes: set[str] | frozenset[str] | None = None,
    recipe_categories: dict[str, list[str]] | None = None,
    last_good_recipes: set[str] | None = None,
) -> None:
    """Add (or replace) per-notebook nav entries in mkdocs.yml.

    Stems in *recipes* (ESMValTool recipes) go in one "ESMValTool recipes" group after the notebooks, each with a
    "Recipe" page instead of a notebook, split into RECIPE_CATEGORIES sub-groups when ``recipe_categories`` is given:

      - ESMValTool recipes:
          - <recipe>:
              - Summary: pages/experiments/<ename>/<recipe>.md
              - Recipe:  pages/experiments/<ename>/recipes/<recipe>.md

    Each notebook gets a top-level entry with summary and notebook sub-pages:

      - <nb>:
          - summary:  pages/experiments/<ename>/<nb>.md
          - notebook: pages/experiments/<ename>/notebooks/<nb>.ipynb

    Notebooks live in a notebooks/ subdirectory to avoid URL collision with the
    summary .md (the hide_pages hook strips 'pages/' from both, so same-stem
    files in the same dir would resolve to the same URL).

    Entries are sorted alphabetically (case-insensitive), so a notebook sits in
    the same place in the nav whichever subset of notebooks a run includes.

    Existing entries for the same notebook name are replaced in-place.
    The mkdocs-jupyter plugin is injected into the plugins list if absent.
    """
    data = _load_mkdocs_yml()
    data = _ensure_mkdocs_jupyter_plugin(data)
    nav = data.get("nav", [])

    exp_dir = f"pages/experiments/{ename}"

    def _points_into_experiments(node) -> bool:
        if isinstance(node, str):
            return "pages/experiments/" in node
        if isinstance(node, dict):
            return any(_points_into_experiments(v) for v in node.values())
        if isinstance(node, list):
            return any(_points_into_experiments(v) for v in node)
        return False

    def _is_experiment_entry(item: dict) -> bool:
        """True for old-style 'Evaluation figures' sections, per-notebook entries and the recipes group,
        i.e. anything whose paths belong to pages/experiments/ (from any previous run)."""
        return "Evaluation figures" in item or _points_into_experiments(item)

    # Remove all stale experiment entries (old structure or previous runs).
    nav = [item for item in nav if not (isinstance(item, dict) and _is_experiment_entry(item))]

    # Append fresh entries in a stable, alphabetical order.
    recipes = recipes or frozenset()

    def _recipe_entry(nb: str) -> dict:
        label = f"{nb} (last successful run)" if last_good_recipes and nb in last_good_recipes else nb
        return {label: [{"Summary": f"{exp_dir}/{nb}.md"}, {"Recipe": f"{exp_dir}/recipes/{nb}.md"}]}

    recipe_groups = group_recipes_by_category([nb for nb in ok_nbs if nb in recipes], recipe_categories)
    if recipe_categories:
        recipe_entries = [{sub: [_recipe_entry(nb) for nb in rs]} for sub, rs in recipe_groups.items()]
    else:
        recipe_entries = [_recipe_entry(nb) for rs in recipe_groups.values() for nb in rs]
    for nb in sorted(ok_nbs, key=str.lower):
        if nb in recipes:
            continue
        nav.append({nb: [
            {"Summary":  f"{exp_dir}/{nb}.md"},
            {"Notebook": f"{exp_dir}/notebooks/{nb}.ipynb"},
        ]})

    if recipe_entries:  # one group after the notebooks, like the landing-page section
        nav.append({RECIPES_CATEGORY: recipe_entries})
    data["nav"] = nav

    if dry_run:
        print(f"[mkdocs] DRY RUN: would update nav in {MKDOCS_YML}")
        print(f"[mkdocs] Would add/replace entries for: {ok_nbs}")
    else:
        _save_mkdocs_yml(data)
        print(f"[mkdocs] Updated nav in {MKDOCS_YML}")
        print(f"[mkdocs] {len(ok_nbs)} notebook(s) added/updated in nav")


# ---------------------------------------------------------------------------
# Top-level pages/index.md update
# ---------------------------------------------------------------------------

#: Hand-written text between these markers in pages/index.md (above the
#: <!-- experiments --> anchor) survives the preamble refresh in update_top_index.
PREAMBLE_EXTRA_START = "<!-- preamble-extra -->"
PREAMBLE_EXTRA_END = "<!-- /preamble-extra -->"


def update_top_index(
    ename: str,
    ok_nbs: list[str],
    failed_nbs: list[str],
    not_run_nbs: list[str],
    run_summary_md: str,
    authors_md: str,
    figshare_url: str | None = None,
    dry_run: bool = False,
    categorised: bool = False,
    categories_source: str | None = None,
    sources: dict[str, dict[str, str]] | None = None,
) -> None:
    """Append or replace an experiment block in the top-level pages/index.md.

    With *categorised*, the intro points readers at the category tables
    (linking *categories_source*, e.g. the tracking issue, when given)
    instead of at the left-hand navigation.

    Each block contains everything a reader needs for an experiment: the author
    list, run summary table, and links to every section page.  There is no
    separate per-experiment index page.

    Blocks are delimited by HTML comments so re-runs update in-place without
    creating duplicates.
    """
    top_index = DOCS_PAGES / "index.md"

    # Always refresh the canonical preamble; preserve the experiment blocks
    # that follow the <!-- experiments --> anchor, plus any hand-written
    # <!-- preamble-extra --> ... <!-- /preamble-extra --> block above it.
    anchor = "<!-- experiments -->"
    old = top_index.read_text() if top_index.exists() else ""
    after = old[old.index(anchor) + len(anchor):] if anchor in old else ""
    head = old[:old.index(anchor)] if anchor in old else old
    extra_m = re.search(
        re.escape(PREAMBLE_EXTRA_START) + r".*?" + re.escape(PREAMBLE_EXTRA_END),
        head,
        flags=re.DOTALL,
    )
    extra = extra_m.group(0) + "\n\n" if extra_m else ""

    if categorised and categories_source:
        m = re.search(r"/issues/(\d+)", categories_source)
        label = f"issue #{m.group(1)}" if m else "this list"
        browse = (f"Diagnostics are grouped below by category, following [{label}]({categories_source});"
                  " the navigation on the left lists all available notebooks alphabetically.")
    elif categorised:
        browse = ("Diagnostics are grouped below by category;"
                  " the navigation on the left lists all available notebooks alphabetically.")
    else:
        browse = "See navigation on the left to browse diagnostics as delineated by notebook."

    model = get_model_name()
    repo_url = get_repo_url()
    repo_name = repo_url.rsplit("/", 1)[-1]
    # Notebooks run from submodules (e.g. access-om3-paper-1 in access-cm3-paper-1) are named too.
    other_repos = {}
    for info in (sources or {}).values():
        other_repos.setdefault(info.get("repo") or "external", info.get("url") or "")
    also = "".join(
        f" and the\n[{r}]({u}/)" if u else f" and the {r}" for r, u in sorted(other_repos.items())
    )
    submodule_md = sources_preamble(ename, sources or {})
    # CITATION.cff authors of each submodule repo, below this repo's.
    other_authors = []
    for info in sorted((sources or {}).values(), key=lambda i: i.get("repo") or ""):
        names = info.get("cff_authors") or (
            cff_author_names(REPO / info["submodule"] / "CITATION.cff") if info.get("submodule") else [])
        slug = "/".join((info.get("url") or "").rstrip("/").split("/")[-2:])
        line = f"`{slug}/` {cff_authors_md(names)}\n\n" if names and slug else ""
        if line and line not in other_authors:
            other_authors.append(line)
    preamble = (
        f"# {model} Evaluation Figures: {ename}\n\n"
        f"Diagnostic figures from {model} experiments, generated by the\n"
        f"[{repo_name}]({repo_url}/){also}\n"
        f"analysis notebooks for **{ename}**. "
        + (f"{submodule_md} " if submodule_md else "")
        + f"{browse}"
        " The website is intended to help users discover and"
        " compare diagnostics. All discussion of the diagnostics occurs on GitHub issues"
        " (see links in run summary table below and figure captions).\n\n"
        + (f"`{get_repo_slug()}/` {authors_md}\n\n" if authors_md else "")
        + "".join(other_authors)
        + extra
        + anchor + "\n"
    )
    content = preamble + after

    block_start = f"<!-- experiment:{ename} -->"
    block_end   = f"<!-- /experiment:{ename} -->"
    figshare_line = (
        f"**Figshare article:** [{figshare_url}]({figshare_url})\n\n"
        if figshare_url else ""
    )
    block = (
        f"{block_start}\n\n"
        f"## Analysis run summary {ename}\n\n"
        + figshare_line
        + run_summary_md + "\n"
        + f"{block_end}\n"
    )

    # Wipe all existing experiment blocks so a new ENAME doesn't accumulate
    # alongside old ones (mirrors update_mkdocs_nav which also resets all entries).
    content = re.sub(
        r"\n*<!-- experiment:[^>]+ -->.*?<!-- /experiment:[^>]+ -->\n?",
        "",
        content,
        flags=re.DOTALL,
    )

    if "<!-- experiments -->" in content:
        content = content.replace("<!-- experiments -->", f"<!-- experiments -->\n\n{block}")
    else:
        content = content.rstrip("\n") + f"\n\n{block}"

    if dry_run:
        print(f"[top-index] DRY RUN: would update {top_index} for {ename}")
    else:
        top_index.parent.mkdir(parents=True, exist_ok=True)
        top_index.write_text(content)
        print(f"[top-index] Updated {top_index} for experiment {ename}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    _check_nci_environment()
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--dry-run", action="store_true",
                   help="Report results and echo git commands without copying files")
    p.add_argument("--skip-figshare", action="store_true",
                   help="Skip Figshare upload even if a token is available")
    p.add_argument("--ename", default=None,
                   help="Override experiment name (default: parsed from mkfigs.sh)")
    p.add_argument("--check-figshare-upload", action="store_true",
                   help="Verify all Figshare URLs are public, then print git commands "
                        "(run AFTER publishing)")
    p.add_argument("--check-figshare-integrity", action="store_true",
                   help="Verify uploads are complete, correct, and duplicate-free "
                        "(run BEFORE publishing)")
    p.add_argument("--fix-duplicates", action="store_true",
                   help="With --check-figshare-integrity: actually delete safe-to-remove "
                        "duplicates (broken stubs, and older copies of an exact duplicate "
                        "matching the local file). Without this, reported but not deleted. "
                        "Ignored with --dry-run. "
                        "Ambiguous duplicates are never auto-deleted regardless of this flag.")
    args = p.parse_args()
    load_model_identity_from_mkfigs_sh()

    mkfigs_version = get_mkfigs_version()
    print(f"[mkfigs] Running from commit {mkfigs_version}")

    ename, esmdir, entries = parse_mkfigs_sh()
    if args.ename:
        ename = args.ename
    try:
        check_unique_stems(entries)
    except ValueError as exc:
        sys.exit(f"ERROR: {exc}")
    # Everything below works with notebook stems; entries may be submodule paths (see _sources.py).
    notebooks = [notebook_stem(e) for e in entries]
    local_entries = {e for e in entries if e == notebook_stem(e)}

    ofol = HERE / f"mkfigs_output_{ename}"
    experiment_docs_dir = DOCS_PAGES / "experiments" / ename
    recipe_stems = set(recipe_stems_in(ofol))
    recipe_stems.update(page.stem for page in (experiment_docs_dir / "recipes").glob("*.md"))
    recipes_mod.check_notebook_collisions(ofol, notebooks, recipe_stems, experiment_docs_dir)

    if args.check_figshare_upload:
        check_figshare_upload_mode(ename)
        return

    if args.check_figshare_integrity:
        check_figshare_integrity_mode(
            ename, fix_duplicates=args.fix_duplicates, dry_run=args.dry_run
        )
        return

    mdfol = ofol / "mkmd"
    run_time = datetime.now(timezone.utc)

    print()
    print("=" * 56)
    print("mkfigs_pushit.py")
    print(f"  Experiment : {ename}")
    print(f"  Output dir : {ofol}")
    if args.dry_run:
        print("  Mode       : DRY RUN (no files will be copied)")
    print("=" * 56)
    print()

    # -----------------------------------------------------------------------
    # Supplement notebook list from output folder when --ename is passed
    # (picks up notebooks run previously that aren't in mkfigs.sh array).
    # -----------------------------------------------------------------------
    if args.ename and ofol.exists():
        suffix = "_rendered.ipynb"
        extra = sorted(
            p.name[: -len(suffix)]
            for p in ofol.glob("*_rendered.ipynb")
            if p.name[: -len(suffix)] not in notebooks
        )
        notebooks = notebooks + extra

    # -----------------------------------------------------------------------
    # Load previously committed URLs before notebook classification so we can
    # detect restored notebooks (in existing_urls but no new PNGs this run).
    # -----------------------------------------------------------------------
    urls_json_path = experiment_docs_dir / "notebooks_urls.json"
    urls_json_rel  = f"documentation/docs/pages/experiments/{ename}/notebooks_urls.json"
    existing_urls: dict[str, str] = {}
    existing_run_times: dict[str, str] = {}
    existing_run_versions: dict[str, str] = {}
    if urls_json_path.exists():
        try:
            _d = json.loads(urls_json_path.read_text())
            existing_run_times = _d.pop("_run_times", {})
            existing_run_versions = _d.pop("_run_versions", {})
            existing_urls = {k: v for k, v in _d.items() if not k.startswith("_")}
        except Exception as exc:
            print(f"WARNING: could not read existing {urls_json_path}: {exc}")

    # -----------------------------------------------------------------------
    # Check each notebook
    # -----------------------------------------------------------------------
    ok_nbs:             list[str] = []
    failed_nbs:         list[str] = []
    not_run_nbs:        list[str] = []
    prev_committed_nbs: list[str] = []

    # See assign_pngs_to_notebooks()'s docstring: a bare f"{nb}_*.png" glob
    # per notebook misattributes PNGs whenever one notebook's name is a
    # prefix of another's (e.g. "MLD" matching "MLD_max"'s PNGs too),
    # which can make a notebook look OK/FAILED based on the wrong PNGs.
    # Resolve ownership once, up front, against the full notebook list.
    # ESMValTool recipes brought in by mkfigs.ingest: every run marker in the output folder. They own PNGs by the
    # same <stem>_NN.png rule, so they join the same pool.
    recipes = recipe_stems_in(ofol)
    pngs_by_notebook = assign_pngs_to_notebooks(mdfol, notebooks + recipes) if mdfol.exists() else {}
    recipe_set: set[str] = set(recipes)
    recipe_pages_dir = experiment_docs_dir / "recipes"
    recipe_status_path = experiment_docs_dir / recipes_mod.STATUS_FILE
    recipe_statuses = recipes_mod.read_site_statuses(recipe_status_path)

    for nb in notebooks:
        rendered = ofol / f"{nb}_rendered.ipynb"
        pngs     = pngs_by_notebook.get(nb, [])
        nb_md    = mdfol / f"{nb}.md"
        # Recipe-only renders may start with the published docs and no restored notebook.
        saved_page = (recipes or recipe_statuses) and (experiment_docs_dir / f"{nb}.md").is_file()
        if existing_urls.get(nb) and not pngs and (rendered.exists() or saved_page):
            prev_committed_nbs.append(nb)
            status = "PREV COMMITTED"
        elif not rendered.exists():
            not_run_nbs.append(nb)
            status = "NOT RUN"
        elif not pngs and not nb_md.exists():
            failed_nbs.append(nb)
            status = "FAILED  (no PNGs or markdown)"
        else:
            ok_nbs.append(nb)
            n_png = len(pngs)
            status = f"OK      ({n_png} PNG{'s' if n_png != 1 else ''})"
        print(f"  {status:<34}  {nb}")

    # ESMValTool recipes: the run marker stands in for <nb>_rendered.ipynb. Only a passed run with PNGs is published.
    for rec in recipes:
        info = read_marker(ofol, rec)
        status = recipes_mod.marker_status(info)
        pngs = pngs_by_notebook.get(rec, [])
        if status == recipes_mod.PASSED and pngs:
            if not (mdfol / f"{rec}.md").is_file():
                sys.exit(f"ERROR: missing {rec}.md. Re-ingest the recipe before publishing.")
            ok_nbs.append(rec)
            recipe_statuses.pop(rec, None)
            label = f"OK      ({len(pngs)} PNG{'s' if len(pngs) != 1 else ''}, recipe)"
        elif status == recipes_mod.UNKNOWN:
            not_run_nbs.append(rec)
            recipe_statuses[rec] = recipes_mod.UNKNOWN
            label = "NOT RUN (recipe: no outputs)"
        else:
            failed_nbs.append(rec)
            recipe_statuses[rec] = recipes_mod.FAILED
            label = "FAILED  (recipe failed or no PNGs)"
        print(f"  {label:<34}  {rec}")

    # Carry unsuccessful statuses across clean output workspaces. A configured
    # notebook can reuse a name for which no recipe artifacts were ever published.
    for rec in notebooks:
        recipe_statuses.pop(rec, None)
    for rec, status in recipe_statuses.items():
        if rec not in recipe_set:
            recipe_set.add(rec)
            (failed_nbs if status == recipes_mod.FAILED else not_run_nbs).append(rec)

    # Any previously committed notebooks absent from this run's notebook list.
    _seen = {*ok_nbs, *failed_nbs, *not_run_nbs, *prev_committed_nbs}
    for nb in existing_urls:
        if nb not in _seen:
            prev_committed_nbs.append(nb)
    # Keep the last successful pages linked separately from the latest status.
    last_good_recipes = set()
    for stem, figures, _ in _recipe_page_pairs(experiment_docs_dir):
        if stem in recipe_statuses and figures.is_file():
            last_good_recipes.add(stem)
        elif stem not in _seen:
            prev_committed_nbs.append(stem)
            recipe_set.add(stem)

    print()
    notebook_issues = _load_notebook_issues(HERE)
    notebook_categories = _load_notebook_categories(HERE)
    categories_source = _load_categories_source(HERE)
    recipe_categories = _load_recipe_categories(HERE)
    # Notebooks from a submodule: where they came from (repo, commit, path), and
    # where their as-run copy goes. A notebook now listed as this repo's own is not.
    sources = {nb: s for nb, s in load_sources(mdfol, urls_json_path).items() if nb not in local_entries}
    _all_listed = ok_nbs + prev_committed_nbs + failed_nbs + not_run_nbs
    # Submodule notebooks with no record yet (not run): describe them from the
    # submodule as it is now, for the Source column only (not saved in _sources).
    shown_sources = dict(sources)
    for e in entries:
        if is_external(e) and notebook_stem(e) not in shown_sources:
            info = describe_source(notebook_path(e, HERE, REPO))
            if not info.get("repo"):  # no git checkout here (e.g. mkfigs-preview's copy): guess from the path
                parent = PurePosixPath(e).parent
                info["repo"] = (parent.parent if parent.name == "notebooks" else parent).name
            shown_sources[notebook_stem(e)] = info
    source_cells = build_source_cells(
        ename, _all_listed, shown_sources, linked={*ok_nbs, *prev_committed_nbs} - set(failed_nbs),
    )
    if source_cells:  # name where each ingested recipe ran (e.g. its ESMValTool Studio block)
        for rec in recipe_set:
            block = ((read_marker(ofol, rec) or {}).get("source") or {}).get("block_title")
            if block:
                source_cells[rec] = f"ESMValTool Studio: *{block}*"
    plain_summary, md_summary = build_run_summary(
        ename, esmdir, ok_nbs, failed_nbs, not_run_nbs, prev_committed_nbs, run_time,
        notebook_issues=notebook_issues,
        categories=notebook_categories,
        existing_run_times=existing_run_times,
        mkfigs_version=mkfigs_version,
        existing_run_versions=existing_run_versions,
        source_cells=source_cells,
        sources_note=sources_note(sources) if source_cells else "",
        source_header=source_header(shown_sources) if source_cells else "Source",
        recipes=recipe_set,
        recipe_categories=recipe_categories,
        last_good_recipes=last_good_recipes,
    )
    print(plain_summary)

    if not ok_nbs and not prev_committed_nbs and not recipe_statuses:
        print("No successful or previously committed notebooks — nothing to push.")
        return

    authors_md = get_authors_md()

    # -----------------------------------------------------------------------
    # Figshare upload (per-notebook: PNGs + rendered notebook with outputs)
    # -----------------------------------------------------------------------
    # notebook_urls maps nb_name -> figshare download URL for the .ipynb file.
    # Written to notebooks_urls.json; consumed by .readthedocs.yaml pre_build.
    notebook_urls: dict[str, str] = {}
    recipe_zip_urls: dict[str, str] = {}  # recipe stem -> Figshare URL of its provenance zip (linked from its page)

    if args.dry_run:
        print(f"[figshare] DRY RUN: would upload PNGs + rendered notebooks from {mdfol} / {ofol}")
    elif args.skip_figshare:
        print("[figshare] Upload skipped (--skip-figshare).")
    else:
        token = resolve_figshare_token()
        if token:
            for nb in ok_nbs:
                nb_url = upload_figshare_for_notebook(mdfol, ofol, ename, nb, token, is_recipe=nb in recipe_set)
                if nb_url:
                    notebook_urls[nb] = nb_url
                if nb in recipe_set:
                    zip_url = upload_figshare_recipe_zip(mdfol, ename, nb, token)
                    if zip_url:
                        recipe_zip_urls[nb] = zip_url
        else:
            print("[figshare] No token found — skipping upload.")
            print("           Set FIGSHARE_TOKEN or store token in ~/.figshare_token")

    # Merge: new-run URLs take priority over previously committed.
    # Before merging, validate any carried-forward entries (notebooks not
    # reprocessed this run) against live Figshare state -- otherwise a
    # stale entry (file id since changed by duplicate cleanup, any
    # re-upload) would silently persist forever through this merge. See
    # FigshareUploader.validate_and_refresh_notebook_urls for the full
    # explanation; this is the same class of bug as the .md file
    # staleness issue fixed elsewhere, just via merge-and-carry-forward
    # instead of a one-shot string replace.
    carried_forward = {nb: u for nb, u in existing_urls.items() if nb not in notebook_urls}
    if carried_forward and not args.dry_run and not args.skip_figshare:
        _token = resolve_figshare_token()
        if _token:
            _uploader = FigshareUploader(_token, ename, str(mdfol))
            _article_id = _uploader._get_or_create_article()
            existing_urls = {
                **existing_urls,
                **_uploader.validate_and_refresh_notebook_urls(_article_id, carried_forward),
            }

    all_notebook_urls = {**existing_urls, **notebook_urls}
    # Track per-notebook run times and package versions for future summary display.
    _ts = run_time.strftime("%Y-%m-%d %H:%M UTC")
    _merged_run_times = {**existing_run_times, **{nb: _ts for nb in ok_nbs}}
    if _merged_run_times:
        all_notebook_urls["_run_times"] = _merged_run_times
    _merged_run_versions = {**existing_run_versions, **{nb: mkfigs_version for nb in ok_nbs}}
    if _merged_run_versions:
        all_notebook_urls["_run_versions"] = _merged_run_versions
    if sources:
        all_notebook_urls["_sources"] = sources
    # Nav includes all notebooks with valid URLs, except those that failed this run.
    failed_set = set(failed_nbs)
    all_nav_nbs = ok_nbs + [nb for nb in prev_committed_nbs if nb not in failed_set] + sorted(last_good_recipes)

    # -----------------------------------------------------------------------
    # Copy files into docs tree
    # -----------------------------------------------------------------------
    print()
    if args.dry_run:
        print("DRY RUN: would copy the following files:")
    else:
        print("Copying files:")

    # Rendered notebooks back into notebooks/ (outputs stripped here, after Figshare upload).
    # A submodule's notebook goes to <repo name>/<nb>.ipynb instead (as_run_path).
    for nb in ok_nbs:
        if nb in recipe_set:
            continue  # recipes have no notebook to copy back (their page is written below)
        src = ofol / f"{nb}_rendered.ipynb"
        dst = as_run_path(nb, sources)
        print(f"  {src.name}  ->  {dst.relative_to(REPO)}  (outputs stripped for git)")
        if not args.dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            subprocess.run(
                ["jupyter", "nbconvert", "--clear-output", "--to", "notebook", "--inplace", str(dst)],
                check=False,
            )

    # Per-notebook markdown files -> docs
    copied_mds: list[Path] = []
    for nb in ok_nbs:
        src_md = mdfol / f"{nb}.md"
        if src_md.exists():
            dst_md = experiment_docs_dir / f"{nb}.md"
            print(f"  mkmd/{nb}.md  ->  {dst_md.relative_to(REPO)}")
            if not args.dry_run:
                dst_md.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_md, dst_md)
                if nb in sources:
                    rewrite_page_header(dst_md, sources[nb], as_run_url(ename, nb, sources))
            copied_mds.append(dst_md)
        else:
            print(f"  WARNING: {src_md} not found — skipping")

    # ESMValTool recipe pages: where the figures came from, and the recipe that produced them.
    for nb in ok_nbs:
        if nb not in recipe_set:
            continue
        dst_page = recipe_pages_dir / f"{nb}.md"
        print(f"  {nb}{recipes_mod.FILLED_SUFFIX}  ->  {dst_page.relative_to(REPO)}")
        if not args.dry_run:
            write_recipe_page(ofol, nb, dst_page, ename, provenance_url=recipe_zip_urls.get(nb))

    # Write notebooks_urls.json so .readthedocs.yaml can download notebooks
    # at build time (notebooks are too large to commit to git).
    if args.dry_run:
        print(f"  [notebooks_urls] DRY RUN: would write {urls_json_path}")
        if all_notebook_urls:
            for nb, url in all_notebook_urls.items():
                print(f"    {nb}: {url}")
        else:
            print("    (no notebook URLs yet — run without --dry-run with a figshare token)")
    else:
        experiment_docs_dir.mkdir(parents=True, exist_ok=True)
        urls_json_path.write_text(json.dumps(all_notebook_urls, indent=2) + "\n")
        print(f"  notebooks_urls.json  ->  {urls_json_rel}")
        for nb, url in all_notebook_urls.items():
            print(f"    {nb}: {url}")

    # The notebook URL manifest is consumed by Read the Docs as downloads.
    # Keep recipe statuses separate, and clear stale statuses after recovery.
    if recipe_statuses or recipe_status_path.is_file():
        if args.dry_run:
            print(f"  [recipe statuses] DRY RUN: would write {recipe_status_path}")
        else:
            recipe_status_path.write_text(json.dumps(recipe_statuses, indent=2, sort_keys=True) + "\n")

    # -----------------------------------------------------------------------
    # Update top-level pages/index.md (authors, run summary, section links)
    # -----------------------------------------------------------------------
    update_top_index(
        ename=ename,
        ok_nbs=ok_nbs,
        failed_nbs=failed_nbs,
        not_run_nbs=not_run_nbs,
        run_summary_md=md_summary,
        authors_md=authors_md,
        figshare_url=_get_figshare_article_url(mdfol, ename),
        dry_run=args.dry_run,
        categorised=bool(notebook_categories),
        categories_source=categories_source,
        sources=shown_sources,
    )

    # -----------------------------------------------------------------------
    # Update mkdocs.yml nav (+ ensure mkdocs-jupyter plugin present)
    # -----------------------------------------------------------------------
    update_mkdocs_nav(ename=ename, ok_nbs=all_nav_nbs, dry_run=args.dry_run, recipes=recipe_set,
                      recipe_categories=recipe_categories, last_good_recipes=last_good_recipes)

    # -----------------------------------------------------------------------
    # Next step: publish on Figshare, then get git commands
    # -----------------------------------------------------------------------
    print()
    _ename_flag = f" --ename {ename}" if args.ename else ""

    if args.dry_run:
        print("DRY RUN complete. No files uploaded or copied.")
        print("Next step: run mkfigs-pushit without --dry-run to upload.")
    elif args.skip_figshare:
        print("Documentation updated locally. Figshare upload skipped.")
        print("No Figshare article was published.")
    elif recipe_statuses and not ok_nbs:
        print("Recipe statuses updated. No new figures or provenance to upload.")
        if all_nav_nbs:
            print(f"To verify existing public links and get the documentation commit commands:\n"
                  f"  mkfigs-pushit --check-figshare-upload{_ename_flag}")
    else:
        print("Files uploaded to Figshare and copied into the docs tree.")
        print()
        print("Next steps:")
        print(
            f"  1. Check private upload integrity:\n"
            f"     mkfigs-pushit --check-figshare-integrity{_ename_flag}"
        )
        print(" 2. Publish the article on Figshare.")
        print(
            f"  3. Check public links:\n"
            f"     mkfigs-pushit --check-figshare-upload{_ename_flag}"
        )

    print()


if __name__ == "__main__":
    main()
