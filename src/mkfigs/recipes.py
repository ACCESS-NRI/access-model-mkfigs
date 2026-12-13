# Copyright 2024 ACCESS-NRI and contributors. See the top-level COPYRIGHT file for details.
# SPDX-License-Identifier: Apache-2.0

"""ESMValTool recipe outputs in an mkfigs output folder: the files mkfigs.ingest writes and pushit reads.

An ESMValTool recipe is run outside mkfigs (e.g. in ESMValTool Studio on ARE). ``mkfigs-ingest-esmvaltool``
(:mod:`mkfigs.ingest`) copies what the website needs from each run into ``mkfigs_output_<ENAME>/``:

* ``mkmd/<stem>_NN.png`` and ``mkmd/<stem>.md``: the plots and their page, the same shape notebooks produce, so pushit's
  Figshare upload, link rewriting and landing-page table work unchanged;
* ``mkmd/<stem>_provenance.zip``: the filled recipe, ESMValTool's per-plot provenance and citations, the main log and
  (when the run has it) the diagnostic source code. Uploaded to Figshare next to the plots;
* ``<stem>_recipe_filled.yml``: ESMValTool's resolved recipe, shown on the recipe page;
* ``<stem>_recipe_run.json``: the *marker*. It plays the role ``<nb>_rendered.ipynb`` plays for a notebook: pushit uses
  its ``status`` to tell OK / FAILED / NOT RUN apart, and the recipe page shows where the run came from.

ESMValTool 2.15 run directory layout: ``<recipe file stem>_<YYYYMMDD_HHMMSS>/`` (UTC) with ``plots/<diag>/<script>/png/``,
``run/<recipe file stem>_filled.yml`` and ``run/main_log.txt``. A recipe submitted as ``recipe.yml`` gives
``recipe_<ts>/`` and ``run/recipe_filled.yml``, whatever its real name.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

RUN_MARKER_SUFFIX = "_recipe_run.json"
STATUS_FILE = "recipe_statuses.json"
FILLED_SUFFIX = "_recipe_filled.yml"
PROVENANCE_ZIP_SUFFIX = "_provenance.zip"
# Marker statuses. "passed" means ESMValTool exited 0 (not that the science was checked).
PASSED, FAILED, UNKNOWN = "passed", "failed", "unknown"


def marker_path(ofol: Path | str, stem: str) -> Path:
    return Path(ofol) / f"{stem}{RUN_MARKER_SUFFIX}"


def filled_recipe_path(ofol: Path | str, stem: str) -> Path:
    return Path(ofol) / f"{stem}{FILLED_SUFFIX}"


def provenance_zip_name(stem: str) -> str:
    return f"{stem}{PROVENANCE_ZIP_SUFFIX}"


def read_marker(ofol: Path | str, stem: str) -> dict | None:
    """Return the run marker for *stem*, or None if there is none (or it is unreadable)."""
    try:
        return json.loads(marker_path(ofol, stem).read_text())
    except (OSError, json.JSONDecodeError):
        return None


def write_marker(ofol: Path | str, stem: str, info: dict) -> Path:
    """Write the marker. ``returncode`` (0 / 1 / None) is filled in from ``status`` for markers that lack it."""
    info = {"recipe": stem, **info}
    info.setdefault("returncode", {PASSED: 0, FAILED: 1}.get(info.get("status")))
    path = marker_path(ofol, stem)
    path.write_text(json.dumps(info, indent=2) + "\n")
    return path


def marker_status(info: dict | None) -> str | None:
    """passed / failed / unknown from a marker's ``status``, or from ``returncode`` alone (None: no marker)."""
    if info is None:
        return None
    if info.get("status") in (PASSED, FAILED, UNKNOWN):
        return info["status"]
    rc = info.get("returncode")
    return UNKNOWN if rc is None else (PASSED if rc == 0 else FAILED)


def read_site_statuses(path: Path) -> dict[str, str]:
    """Read latest unsuccessful recipe outcomes saved beside the generated pages."""
    if not path.is_file():
        return {}
    try:
        statuses = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise SystemExit(f"ERROR: cannot read recipe statuses from {path}: {exc}") from exc
    if not isinstance(statuses, dict) or any(status not in (FAILED, UNKNOWN) for status in statuses.values()):
        raise SystemExit(f"ERROR: invalid recipe statuses in {path}")
    return statuses


def recipe_stems_in(ofol: Path | str) -> list[str]:
    """Stems of every recipe that has a run marker in *ofol*."""
    ofol = Path(ofol)
    if not ofol.is_dir():
        return []
    return sorted(p.name[: -len(RUN_MARKER_SUFFIX)] for p in ofol.glob(f"*{RUN_MARKER_SUFFIX}"))


def check_notebook_collisions(
    ofol: Path, notebook_stems: Iterable[str], recipe_stems: Iterable[str], experiment_docs_dir: Path,
) -> None:
    """Stop before writing files whose names would be shared by recipes and notebooks."""
    recipes = set(recipe_stems)
    if not recipes:
        return

    notebooks = set(notebook_stems)
    notebooks.update(p.name.removesuffix("_rendered.ipynb") for p in ofol.glob("*_rendered.ipynb"))
    try:
        saved_urls = json.loads((experiment_docs_dir / "notebooks_urls.json").read_text())
    except (OSError, json.JSONDecodeError):
        saved_urls = {}
    if isinstance(saved_urls, dict):
        notebooks.update(stem for stem in saved_urls if not stem.startswith("_"))

    overlaps = sorted(recipes & notebooks)
    if overlaps:
        raise SystemExit(f"ERROR: recipe name conflicts with a notebook: {', '.join(overlaps)}")


_RUN_DIR_RE = re.compile(r"_(\d{8})_(\d{6})$")


def is_run_dir(path: Path) -> bool:
    path = Path(path)
    return path.is_dir() and bool(_RUN_DIR_RE.search(path.name)) and (path / "run").is_dir()


def find_run_dir(output_dir: Path) -> Path | None:
    """*output_dir* itself if it is an ESMValTool run directory, else the newest one directly under it."""
    output_dir = Path(output_dir)
    if is_run_dir(output_dir):
        return output_dir
    if not output_dir.is_dir():
        return None
    runs = sorted((p for p in output_dir.iterdir() if is_run_dir(p)), key=lambda p: _RUN_DIR_RE.search(p.name).groups())
    return runs[-1] if runs else None


def run_finished(run_dir: Path) -> str | None:
    """Start time encoded in the run directory name, as ``YYYY-MM-DD HH:MM UTC``."""
    m = _RUN_DIR_RE.search(Path(run_dir).name)
    if not m:
        return None
    d, t = m.groups()
    return f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]} UTC"


def find_filled_recipe(run_dir: Path, recipe_stem: str | None = None) -> Path | None:
    """ESMValTool's resolved recipe, ``run/<recipe stem>_filled.yml`` (any ``*_filled.yml`` as a fallback)."""
    run = Path(run_dir) / "run"
    if recipe_stem and (run / f"{recipe_stem}_filled.yml").is_file():
        return run / f"{recipe_stem}_filled.yml"
    others = sorted(run.glob("*_filled.yml"))
    return others[0] if others else None


_VERSION_LINE = re.compile(r"\]\s+([A-Za-z][\w.-]*):\s+(\S+)\s*$")


def versions_from_log(run_dir: Path) -> dict[str, str]:
    """Package versions from the "Package versions" block ESMValCore writes at the top of ``run/main_log.txt``."""
    log = Path(run_dir) / "run" / "main_log.txt"
    found: dict[str, str] = {}
    try:
        lines = log.read_text(errors="replace").splitlines()[:400]
    except OSError:
        return found
    inside = False
    for line in lines:
        if "Package versions" in line:
            inside = True
            continue
        if inside:
            if line.rstrip().endswith("----------------"):
                if found:
                    break
                continue
            m = _VERSION_LINE.search(line)
            if not m:
                break
            found[m.group(1)] = m.group(2)
    return found


def plot_caption(png: Path) -> str | None:
    """The caption the diagnostic recorded for *png* in its ``<name>_provenance.xml`` (None if there is none)."""
    xml = png.with_name(f"{png.stem}_provenance.xml")
    if not xml.is_file():
        return None
    try:
        # ESMValTool writes the diagnostic's record attributes as namespaced elements, e.g. <attribute:caption>.
        for _, elem in ET.iterparse(xml):
            if elem.tag.rsplit("}", 1)[-1] == "caption":
                text = (elem.text or "").strip()
                if text:
                    return " ".join(text.split())
    except ET.ParseError:
        return None
    return None


def _fence(body: str) -> str:
    return "`" * max(3, max((len(m) for m in re.findall(r"`+", body)), default=0) + 1)


def write_recipe_page(
    ofol: Path | str, stem: str, dest_md: Path, ename: str, provenance_url: str | None = None,
) -> Path:
    """Write ``recipes/<stem>.md``: where the figures came from, the tool versions and the recipe that made them.

    *provenance_url* links the provenance zip (its Figshare URL; without one, the local assets path the preview uses).
    The body is wrapped in a Jinja raw block for sites that render Markdown through mkdocs-macros (OM3 does).
    The raw tags sit inside HTML comments: macros strips the tags and leaves empty comments; a site without
    macros (CM3) gets plain comments, which Markdown hides.
    """
    info = read_marker(ofol, stem) or {}
    src = info.get("source") or {}
    filled = filled_recipe_path(ofol, stem)
    body = filled.read_text() if filled.is_file() else "# resolved recipe not found in the run output\n"
    fence = _fence(body)
    lines = [
        "<!-- {% raw %} -->",
        f"# {stem}",
        "",
        f"ESMValTool recipe that produced the figures for experiment **{ename}**. [Back to the figures](../{stem}.md).",
        "",
        "These figures were made by running ESMValTool outside mkfigs; mkfigs only collected and published them.",
        "",
        "| | |",
        "|---|---|",
    ]
    rows = [
        ("Recipe", f"`{src['recipe_path']}`" if src.get("recipe_path") else None),
        ("Run", src.get("block_title") and f"ESMValTool Studio block *{src['block_title']}*"
         + (f" ({src['release_label']})" if src.get("release_label") else "")),
        ("Run started", info.get("finished")),
        ("ESMValTool exit status", {PASSED: "0 (passed)", FAILED: "non-zero (failed)"}.get(info.get("status"))),
        ("Run directory (Gadi)", f"`{info['run_dir']}`" if info.get("run_dir") else None),
        ("Plots", str(info["n_plots"]) if info.get("n_plots") is not None else None),
    ]
    rows += [(name, ver) for name, ver in sorted((info.get("versions") or {}).items())]
    lines += [f"| {k} | {v} |" for k, v in rows if v]
    lines.append("")
    if src.get("description"):
        lines += [f"> {' '.join(str(src['description']).split())}", ""]
    if info.get("provenance_zip"):
        href = provenance_url or f"/assets/experiments/{ename}/{info['provenance_zip']}"
        lines += [
            f"**Provenance:** [{info['provenance_zip']}]({href}) holds this run's filled recipe, ESMValTool's"
            " per-plot provenance (`*_provenance.xml`) and citations (`*_citation.bibtex`), its main log"
            + (" and the diagnostic source code" if info.get("diagnostic_scripts") else "") + ".",
            "",
        ]
    scripts = info.get("diagnostic_scripts") or []
    if scripts:
        lines += ["## Diagnostic scripts", "", "| Diagnostic | Script | sha256 |", "|---|---|---|"]
        lines += [
            f"| `{s.get('diagnostic', '')}/{s.get('task', '')}` | `{s.get('source') or s.get('declared_script', '')}`"
            f" | `{(s.get('sha256') or '')[:12]}` |"
            for s in scripts
        ]
        lines.append("")
    lines += [
        "## Recipe",
        "",
        "ESMValTool's resolved copy of the recipe (`*_filled.yml`), i.e. what actually ran.",
        "",
        f"{fence}yaml",
        body.rstrip("\n"),
        fence,
        "",
        "<!-- {% endraw %} -->",
        "",
    ]
    dest_md.parent.mkdir(parents=True, exist_ok=True)
    dest_md.write_text("\n".join(lines))
    return dest_md
