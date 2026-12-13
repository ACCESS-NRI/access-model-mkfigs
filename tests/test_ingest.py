"""Bringing ESMValTool runs made elsewhere into mkfigs (mkfigs.ingest, mkfigs.recipes) and publishing them (pushit).

The fake run directories and ESMValTool Studio block copy the layout of the shared CM3 examples on Gadi
(/g/data/zv30/esmvaltool-results, ESMValTool 2.15, Studio format esmval-studio-evaluation-v1), checked 2026-12-08.
"""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from mkfigs import ingest, preview_branch, pushit, recipes

from .conftest import make_png, make_rendered_notebook

ENAME = "test_experiment_01"

MAIN_LOG = """\
INFO    [1519332] Package versions
INFO    [1519332] ----------------
INFO    [1519332] ESMValCore: 2.15.0
INFO    [1519332] access_moppy: 1.8.5
INFO    [1519332] ESMValTool: 2.15.0
INFO    [1519332] ----------------
INFO    [1519332] Reading configuration files from:
"""

PROVENANCE = """<?xml version='1.0' encoding='UTF-8'?>
<prov:document xmlns:prov="http://www.w3.org/ns/prov#" xmlns:attribute="https://www.esmvaltool.org/attribute">
  <prov:entity prov:id="file:/scratch/x/plot.png">
    <attribute:caption>{caption}</attribute:caption>
  </prov:entity>
</prov:document>
"""


def make_run_dir(parent: Path, name="recipe", stamp="20261204_083319", plots=("diag/script/png/fig_a.png",),
                 success=True, caption="Zonal  structure\n of SST.") -> Path:
    """A fake ESMValTool run directory: plots with provenance, run/ with logs and the filled recipe, a preproc file."""
    run_dir = parent / f"{name}_{stamp}"
    for rel in plots:
        png = run_dir / "plots" / rel
        png.parent.mkdir(parents=True, exist_ok=True)
        make_png(png)
        if caption:
            png.with_name(f"{png.stem}_provenance.xml").write_text(PROVENANCE.format(caption=caption))
        png.with_name(f"{png.stem}_citation.bibtex").write_text("@misc{x}\n")
    (run_dir / "run").mkdir(parents=True, exist_ok=True)
    (run_dir / "run" / f"{name}.yml").write_text("documentation:\n  title: Demo\n")
    (run_dir / "run" / f"{name}_filled.yml").write_text("documentation:\n  title: Demo (filled)\n")
    (run_dir / "run" / "main_log.txt").write_text(MAIN_LOG + ("INFO    Run was successful\n" if success else "ERROR boom\n"))
    (run_dir / "preproc" / "diag").mkdir(parents=True)
    (run_dir / "preproc" / "diag" / "big.nc").write_bytes(b"0" * 100)
    return run_dir


def make_studio_block(root: Path) -> Path:
    """A Studio block with a passed recipe (2 plots + diagnostic source), a failed one and an unknown one."""
    block = root / "studio-abc123"
    items = [
        {"path": "enso/recipe_enso_demo.yml", "title": "demo", "status": "passed", "has_outputs": True},
        {"path": "cm3/ocean/recipe_bad.yml", "title": "bad", "status": "failed", "has_outputs": True},
        {"path": "cm3/ocean/recipe_missing.yml", "title": "missing", "status": "unknown", "has_outputs": False},
    ]
    block.mkdir(parents=True)
    (block / "studio-result.json").write_text(json.dumps({
        "format": "esmval-studio-evaluation-v1", "id": "abc123", "title": "CM3 · Demo",
        "description": f"Experiment: {ENAME}. Demo block.", "release_label": "Demo · December",
        "evaluated_at": "2026-12-07T04:50:09+00:00", "published_at": "2026-12-08T03:56:38+00:00",
        "published_by": "someone", "items": items,
    }))
    out0 = block / "items" / "0" / "output"
    make_run_dir(out0, plots=("m/plot_script/png/ACCESS-CM3_09pattern.png", "m/plot_script/png/ACCESS-CM3_10lifecycle.png"))
    ds = out0 / "diagnostic-source"
    (ds / "custom").mkdir(parents=True)
    (ds / "custom" / "diag.py").write_text("print('diag')\n")
    (ds / "scripts.json").write_text(json.dumps({"scripts": [
        {"diagnostic": "m", "task": "plot_script", "source": "custom/diag.py", "sha256": "ab" * 32}]}))
    make_run_dir(block / "items" / "1" / "output", plots=("x/png/partial.png",), success=False)
    return block


# ---------------------------------------------------------------------------
# recipes helpers
# ---------------------------------------------------------------------------

def test_find_run_dir_accepts_the_run_dir_or_its_parent_and_picks_the_newest(tmp_path):
    old = make_run_dir(tmp_path, stamp="20261101_000000")
    new = make_run_dir(tmp_path, stamp="20261204_083319")
    (tmp_path / "not_a_run_20261205_000000").mkdir()  # no run/
    assert recipes.find_run_dir(tmp_path) == new
    assert recipes.find_run_dir(old) == old
    assert recipes.find_run_dir(tmp_path / "nowhere") is None
    assert recipes.run_finished(new) == "2026-12-04 08:33 UTC"


def test_versions_and_captions_come_from_the_run(tmp_path):
    run_dir = make_run_dir(tmp_path)
    assert recipes.versions_from_log(run_dir) == {"ESMValCore": "2.15.0", "access_moppy": "1.8.5", "ESMValTool": "2.15.0"}
    png = next((run_dir / "plots").rglob("*.png"))
    assert recipes.plot_caption(png) == "Zonal structure of SST."
    png.with_name(f"{png.stem}_provenance.xml").write_text("<not xml")
    assert recipes.plot_caption(png) is None


def test_marker_status_also_reads_returncode_only_markers():
    assert recipes.marker_status(None) is None
    assert recipes.marker_status({"returncode": 0}) == recipes.PASSED
    assert recipes.marker_status({"returncode": 2}) == recipes.FAILED
    assert recipes.marker_status({"returncode": None}) == recipes.UNKNOWN
    assert recipes.marker_status({"status": "failed", "returncode": 0}) == recipes.FAILED


def test_write_recipe_page_embeds_the_recipe_safely(tmp_path):
    ofol = tmp_path / f"mkfigs_output_{ENAME}"
    ofol.mkdir()
    recipes.write_marker(ofol, "demo", {"status": "passed", "versions": {"ESMValTool": "2.15.0"},
                                        "provenance_zip": "demo_provenance.zip",
                                        "source": {"recipe_path": "enso/demo.yml", "block_title": "CM3 · Demo"}})
    # a recipe containing a code fence and Jinja-looking text must neither break the page nor be rendered
    recipes.filled_recipe_path(ofol, "demo").write_text("note: |\n  ```\n  {{ not_jinja }}\n  ```\n")
    page = recipes.write_recipe_page(ofol, "demo", tmp_path / "pages" / "recipes" / "demo.md", ENAME)
    text = page.read_text()
    assert text.startswith("<!-- {% raw %} -->") and text.rstrip().endswith("<!-- {% endraw %} -->")
    assert "````yaml" in text and "| ESMValTool | 2.15.0 |" in text and "| ESMValTool exit status | 0 (passed) |" in text
    assert "[Back to the figures](../demo.md)" in text and "*CM3 · Demo*" in text
    assert f"(/assets/experiments/{ENAME}/demo_provenance.zip)" in text
    body = text.split("````yaml\n")[1].split("\n````")[0]
    assert yaml.safe_load(body)["note"].startswith("```")
    url = "https://ndownloader.figshare.com/files/123"
    assert f"({url})" in recipes.write_recipe_page(ofol, "demo", page, ENAME, provenance_url=url).read_text()


# ---------------------------------------------------------------------------
# mkfigs.ingest
# ---------------------------------------------------------------------------

def _ingest(repo: Path, *args: str) -> int:
    with patch("mkfigs.ingest.find_notebooks_dir", return_value=repo / "notebooks"):
        return ingest.main(list(args))


def test_ingest_studio_block(fake_paper_repo, tmp_path, capsys):
    block = make_studio_block(tmp_path / "shared")
    assert _ingest(fake_paper_repo, "--studio-block", str(block)) == 0
    ofol = fake_paper_repo / "notebooks" / f"mkfigs_output_{ENAME}"   # ENAME read from mkfigs.sh
    mkmd = ofol / "mkmd"
    out = capsys.readouterr().out
    assert "PASSED (2 plots)" in out and "1 failed, 1 passed, 1 unknown" in out

    # passed: PNGs, page with captions, filled recipe, marker, provenance zip (no data)
    assert sorted(p.name for p in mkmd.glob("*.png")) == ["recipe_enso_demo_01.png", "recipe_enso_demo_02.png"]
    md = (mkmd / "recipe_enso_demo.md").read_text()
    assert "produced by ESMValTool recipe `enso/recipe_enso_demo.yml` (ESMValTool Studio block *CM3 · Demo*)" in md
    assert "## m/plot_script/ACCESS-CM3_09pattern" in md and "Caption: Zonal structure of SST." in md
    assert f"(/assets/experiments/{ENAME}/recipe_enso_demo_02.png)" in md
    assert "Demo (filled)" in recipes.filled_recipe_path(ofol, "recipe_enso_demo").read_text()
    info = recipes.read_marker(ofol, "recipe_enso_demo")
    assert info["status"] == "passed" and info["returncode"] == 0 and info["n_plots"] == 2
    assert info["versions"]["ESMValTool"] == "2.15.0" and info["finished"] == "2026-12-04 08:33 UTC"
    assert info["source"]["block_title"] == "CM3 · Demo" and "published_by" not in info["source"]
    assert info["diagnostic_scripts"][0]["source"] == "custom/diag.py"
    with zipfile.ZipFile(mkmd / info["provenance_zip"]) as zf:
        names = set(zf.namelist())
    assert {"run/recipe_filled.yml", "run/recipe.yml", "run/main_log.txt", "diagnostic-source/custom/diag.py",
            "plots/m/plot_script/png/ACCESS-CM3_09pattern_provenance.xml",
            "plots/m/plot_script/png/ACCESS-CM3_10lifecycle_citation.bibtex"} <= names
    assert not any(n.endswith((".nc", ".png")) for n in names)

    # failed (even with a plot on disk) and unknown: a marker only
    for stem, status in (("recipe_bad", "failed"), ("recipe_missing", "unknown")):
        assert recipes.read_marker(ofol, stem)["status"] == status
        assert not (mkmd / f"{stem}.md").exists() and not list(mkmd.glob(f"{stem}_*"))


def test_reingesting_replaces_earlier_output_and_only_selected_recipes(fake_paper_repo, tmp_path):
    block = make_studio_block(tmp_path / "shared")
    _ingest(fake_paper_repo, "--studio-block", str(block))
    mkmd = fake_paper_repo / "notebooks" / f"mkfigs_output_{ENAME}" / "mkmd"
    make_png(mkmd / "recipe_enso_demo_03.png")  # left over from a bigger earlier run
    make_png(mkmd / "recipe_enso_demo_extra_01.png")  # another recipe's, must survive
    _ingest(fake_paper_repo, "--studio-block", str(block), "--recipe", "recipe_enso_demo")
    assert not (mkmd / "recipe_enso_demo_03.png").exists() and (mkmd / "recipe_enso_demo_extra_01.png").exists()
    assert (mkmd / "recipe_enso_demo.md").read_text().count("\n## ") == 2
    with pytest.raises(SystemExit, match="not in this input: nope"):
        _ingest(fake_paper_repo, "--studio-block", str(block), "--recipe", "nope")


def test_ingest_plain_run_dirs(fake_paper_repo, tmp_path):
    ok = make_run_dir(tmp_path / "a", name="recipe_ok")
    bad = make_run_dir(tmp_path / "b", name="recipe_bad", success=False)
    _ingest(fake_paper_repo, "--run-dir", str(ok.parent), "--run-dir", str(bad), "--ename", "other_exp")
    ofol = fake_paper_repo / "notebooks" / "mkfigs_output_other_exp"
    assert recipes.read_marker(ofol, "recipe_ok")["status"] == "passed"
    assert recipes.read_marker(ofol, "recipe_bad")["status"] == "failed"
    assert (ofol / "mkmd" / "recipe_ok_01.png").exists()
    with pytest.raises(SystemExit, match="no ESMValTool run directory"):
        _ingest(fake_paper_repo, "--run-dir", str(tmp_path / "empty"))
    with pytest.raises(SystemExit, match="use --studio-block|with --studio-block"):
        _ingest(fake_paper_repo, "--run-dir", str(make_run_dir(tmp_path / "c")))  # named recipe_<ts>


def test_ingest_refuses_two_recipes_with_the_same_page_name(fake_paper_repo, tmp_path):
    run_a = make_run_dir(tmp_path / "a", name="recipe_same")
    run_b = make_run_dir(tmp_path / "b", name="recipe_same")
    with pytest.raises(SystemExit, match="same page name: recipe_same"):
        _ingest(fake_paper_repo, "--run-dir", str(run_a), "--run-dir", str(run_b))


# ---------------------------------------------------------------------------
# pushit with ingested recipes
# ---------------------------------------------------------------------------

def _run_pushit(args):
    with patch.object(sys, "argv", ["mkfigs-pushit", *args]), patch.object(pushit.subprocess, "run") as mock_run:
        pushit.main()
    return mock_run


def _notebook_output(repo: Path) -> Path:
    ofol = repo / "notebooks" / f"mkfigs_output_{ENAME}"
    (ofol / "mkmd").mkdir(parents=True, exist_ok=True)
    make_rendered_notebook(ofol / "SST_rendered.ipynb")
    make_png(ofol / "mkmd" / "SST_01.png")
    (ofol / "mkmd" / "SST.md").write_text("# SST\n")
    return ofol


def test_ingest_refuses_notebook_collision_before_writing(patch_repo_paths, tmp_path):
    repo = patch_repo_paths
    ofol = _notebook_output(repo)
    before = {p.relative_to(ofol): p.read_bytes() for p in ofol.rglob("*") if p.is_file()}
    good = make_run_dir(tmp_path / "valid", name="recipe_good")
    collision = make_run_dir(tmp_path / "collision", name="SST", success=False)

    with pytest.raises(SystemExit, match="recipe name conflicts with a notebook: SST"):
        _ingest(repo, "--run-dir", str(good), "--run-dir", str(collision))

    after = {p.relative_to(ofol): p.read_bytes() for p in ofol.rglob("*") if p.is_file()}
    assert after == before


def test_pushit_refuses_notebook_collision_in_existing_ingest(patch_repo_paths):
    ofol = _notebook_output(patch_repo_paths)
    recipes.write_marker(ofol, "SST", {"status": "passed"})

    with pytest.raises(SystemExit, match="recipe name conflicts with a notebook: SST"):
        _run_pushit(["--skip-figshare"])

    exp = patch_repo_paths / "documentation" / "docs" / "pages" / "experiments" / ENAME
    assert not exp.exists()


def _nav(repo: Path) -> dict:
    nav = yaml.safe_load((repo / "documentation" / "mkdocs.yml").read_text())["nav"]
    return {next(iter(i)): i[next(iter(i))] for i in nav[1:]}


def _recipe_nav(stem: str) -> dict:
    return {stem: [{"Summary": f"pages/experiments/{ENAME}/{stem}.md"},
                   {"Recipe": f"pages/experiments/{ENAME}/recipes/{stem}.md"}]}


def test_pushit_publishes_ingested_recipes_alongside_notebooks(patch_repo_paths, tmp_path):
    repo = patch_repo_paths
    _notebook_output(repo)
    _ingest(repo, "--studio-block", str(make_studio_block(tmp_path / "shared")))

    mock_run = _run_pushit(["--skip-figshare"])

    docs = repo / "documentation" / "docs" / "pages"
    exp = docs / "experiments" / ENAME
    assert (exp / "recipe_enso_demo.md").exists() and (exp / "SST.md").exists()
    page = (exp / "recipes" / "recipe_enso_demo.md").read_text()
    assert "Demo (filled)" in page and "CM3 · Demo" in page
    assert not (exp / "recipes" / "recipe_bad.md").exists() and not (exp / "recipe_bad.md").exists()
    assert not (repo / "notebooks" / "recipe_enso_demo.ipynb").exists()
    cleared = [c.args[0][-1] for c in mock_run.call_args_list if "--clear-output" in c.args[0]]
    assert cleared == [str(repo / "notebooks" / "SST.ipynb")]
    # recipes are not notebooks: RTD must never try to download one as <stem>.ipynb
    assert not {"recipe_enso_demo", "recipe_bad"} & set(json.loads((exp / "notebooks_urls.json").read_text()))

    nav = _nav(repo)
    assert list(nav)[-1] == pushit.RECIPES_CATEGORY and "recipe_enso_demo" not in nav
    assert nav[pushit.RECIPES_CATEGORY] == [_recipe_nav("recipe_enso_demo")]
    assert nav["SST"][1] == {"Notebook": f"pages/experiments/{ENAME}/notebooks/SST.ipynb"}

    index = (docs / "index.md").read_text()
    assert "| Notebook / recipe |" in index and "Notebooks / recipes run" in index
    assert f"[Recipe](experiments/{ENAME}/recipes/recipe_enso_demo.md)" in index
    assert f"[Notebook](experiments/{ENAME}/notebooks/SST/)" in index
    recipes_at = index.index(f"### {pushit.RECIPES_CATEGORY}")
    assert index.index("`SST`") < recipes_at < index.index("`recipe_enso_demo`")
    assert "| `recipe_bad` | ❌ No |" in index and "| `recipe_missing` | ⏭ Not run |" in index


def test_pushit_uploads_recipe_pngs_and_zip_and_links_the_zip(patch_repo_paths, tmp_path, figshare_token):
    repo = patch_repo_paths
    _ingest(repo, "--studio-block", str(make_studio_block(tmp_path / "shared")))
    url = "https://ndownloader.figshare.com/files/42"
    with patch.object(pushit, "upload_figshare_for_notebook", return_value=None) as up, \
         patch.object(pushit.FigshareUploader, "upload", return_value=url) as up_zip, \
         patch.object(pushit, "_get_figshare_article_url", return_value=None):
        _run_pushit([])
    assert [(c.args[3], c.kwargs["is_recipe"]) for c in up.call_args_list] == [("recipe_enso_demo", True)]
    assert Path(up_zip.call_args.args[0]).name == "recipe_enso_demo_provenance.zip"
    page = repo / "documentation" / "docs" / "pages" / "experiments" / ENAME / "recipes" / "recipe_enso_demo.md"
    assert f"[recipe_enso_demo_provenance.zip]({url})" in page.read_text()


def test_integrity_checks_recipe_only_uploads(patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys):
    repo = patch_repo_paths
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "run", name="recipe_demo")))
    mdfol = repo / "notebooks" / f"mkfigs_output_{ENAME}" / "mkmd"
    title = pushit.FigshareUploader(figshare_token, ENAME, str(mdfol)).article_title
    article_id = fake_figshare.seed_article(title)

    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity"])

    assert exc.value.code == 1
    missing = capsys.readouterr().out
    assert "MISSING   recipe_demo_01.png" in missing
    assert "MISSING   recipe_demo_provenance.zip" in missing

    _run_pushit([])
    capsys.readouterr()
    _run_pushit(["--check-figshare-integrity"])
    assert "all 2 file(s) present and correct" in capsys.readouterr().out

    stub_id = fake_figshare.seed_file(article_id, "recipe_demo_01.png", b"", status="created")
    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity", "--fix-duplicates", "--dry-run"])

    assert exc.value.code == 1
    assert f"would delete id {stub_id} (dry run)" in capsys.readouterr().out
    assert fake_figshare.deleted_file_ids == []


def test_integrity_accepts_mixed_notebook_and_recipe_uploads(
    patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys,
):
    repo = patch_repo_paths
    _notebook_output(repo)
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "run", name="recipe_demo")))
    _run_pushit([])
    capsys.readouterr()

    _run_pushit(["--check-figshare-integrity"])

    assert "all 4 file(s) present and correct" in capsys.readouterr().out


def test_figshare_checks_ignore_citations_in_retained_recipe_yaml(
    patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys,
):
    repo = patch_repo_paths
    run = make_run_dir(tmp_path / "run", name="recipe_demo")
    (run / "run" / "recipe_demo_filled.yml").write_text(
        "dataset_citation: https://ndownloader.figshare.com/files/99999\n"
    )
    _ingest(repo, "--run-dir", str(run))
    _run_pushit([])
    ofol = repo / "notebooks" / f"mkfigs_output_{ENAME}"
    ofol.rename(tmp_path / "previous-output")
    ofol.mkdir()
    capsys.readouterr()

    _run_pushit(["--check-figshare-integrity"])

    assert "all 2 file(s) present and correct" in capsys.readouterr().out
    with patch.object(pushit, "_check_figshare_urls", return_value=True) as check:
        _run_pushit(["--check-figshare-upload"])
    assert len(check.call_args.args[0]) == 2
    assert all("99999" not in url for url in check.call_args.args[0].values())


@pytest.mark.parametrize("relative", [False, True], ids=["local-preview", "branch-preview"])
def test_public_check_rejects_preview_only_recipe_assets(patch_repo_paths, tmp_path, capsys, relative):
    repo = patch_repo_paths
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "run", name="recipe_demo")))
    _run_pushit(["--skip-figshare"])
    pages = repo / "documentation" / "docs" / "pages"
    if relative:
        preview_branch.relative_asset_links(pages, ENAME)
    exp = pages / "experiments" / ENAME
    (exp / "notebooks_urls.json").write_text(json.dumps({"SST": "https://ndownloader.figshare.com/files/42"}))

    with patch.object(pushit, "_check_figshare_urls", return_value=True) as check:
        with pytest.raises(SystemExit) as exc:
            _run_pushit(["--check-figshare-upload"])

    assert exc.value.code == 1
    check.assert_not_called()
    out = capsys.readouterr().out
    assert "recipe_demo_01.png" in out
    assert "recipe_demo_provenance.zip" in out


@pytest.mark.parametrize("mode", ["--check-figshare-integrity", "--check-figshare-upload"])
@pytest.mark.parametrize("missing", ["figures", "details", "one image", "zip link"])
def test_recipe_checks_reject_incomplete_pages(
    patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys, mode, missing,
):
    repo = patch_repo_paths
    run = make_run_dir(tmp_path / "run", name="recipe_demo", plots=("a.png", "b.png"))
    _ingest(repo, "--run-dir", str(run))
    _run_pushit([])
    exp = repo / "documentation" / "docs" / "pages" / "experiments" / ENAME
    figures = exp / "recipe_demo.md"
    details = exp / "recipes" / "recipe_demo.md"
    if missing == "figures":
        figures.unlink()
    elif missing == "details":
        details.unlink()
        # A retained recipe can outlive its local run marker.
        ofol = repo / "notebooks" / f"mkfigs_output_{ENAME}"
        ofol.rename(tmp_path / "previous-output")
        ofol.mkdir()
    elif missing == "one image":
        lines = figures.read_text().splitlines()
        lines.pop(next(i for i, line in enumerate(lines) if line.startswith("![")))
        figures.write_text("\n".join(lines))
    else:
        details.write_text("\n".join(
            line for line in details.read_text().splitlines() if not line.startswith("**Provenance:**")
        ))
    capsys.readouterr()

    with patch.object(pushit, "_check_figshare_urls", return_value=True) as check:
        with pytest.raises(SystemExit) as exc:
            _run_pushit([mode])

    assert exc.value.code == 1
    check.assert_not_called()
    out = capsys.readouterr().out
    assert "Incomplete recipe" in out and "recipe_demo" in out
    assert "git add " not in out


def test_missing_recipe_markdown_stops_before_upload(patch_repo_paths, tmp_path, fake_figshare, figshare_token):
    repo = patch_repo_paths
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "run", name="recipe_demo")))
    (repo / "notebooks" / f"mkfigs_output_{ENAME}" / "mkmd" / "recipe_demo.md").unlink()

    with pytest.raises(SystemExit, match="recipe_demo.md"):
        _run_pushit([])

    assert not fake_figshare._articles
    assert not (repo / "documentation" / "docs" / "pages" / "experiments" / ENAME).exists()


def test_recipe_without_a_new_run_stays_listed_as_previously_committed(patch_repo_paths):
    repo = patch_repo_paths
    _notebook_output(repo)
    page = repo / "documentation" / "docs" / "pages" / "experiments" / ENAME / "recipes" / "demo.md"
    page.parent.mkdir(parents=True)
    page.write_text("committed earlier\n")

    _run_pushit(["--skip-figshare"])

    index = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    assert "| `demo` | ✅ Yes (earlier run) |" in index
    nav = yaml.safe_load((repo / "documentation" / "mkdocs.yml").read_text())["nav"]
    assert {pushit.RECIPES_CATEGORY: [_recipe_nav("demo")]} in nav
    assert page.read_text() == "committed earlier\n"


@pytest.mark.parametrize(
    ("outcome", "row_status"), [("failed", "❌ No"), ("unknown", "⏭ Not run"), ("no-plots", "❌ No")],
)
def test_unsuccessful_recipe_rerun_keeps_latest_status_and_labels_last_good(
    patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys, outcome, row_status,
):
    repo = patch_repo_paths
    stem = "recipe_demo"
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "first", name=stem)))
    _run_pushit([])
    pages = repo / "documentation" / "docs" / "pages"
    exp = pages / "experiments" / ENAME
    figures, details = exp / f"{stem}.md", exp / "recipes" / f"{stem}.md"
    original_pages = [p.read_bytes() for p in (figures, details)]
    index = pages / "index.md"

    rerun = make_run_dir(tmp_path / "second", name=stem,
                         plots=() if outcome == "no-plots" else ("diag/png/partial.png",),
                         success=outcome == "no-plots")
    if outcome == "unknown":
        (rerun / "run" / "main_log.txt").unlink()
    _ingest(repo, "--run-dir", str(rerun))
    _run_pushit(["--skip-figshare"])

    assert f"| `{stem}` | {row_status} |" in index.read_text()
    assert "[Last successful figures]" in index.read_text()
    assert set(_nav(repo)[pushit.RECIPES_CATEGORY][0]) == {f"{stem} (last successful run)"}
    assert [p.read_bytes() for p in (figures, details)] == original_pages

    ofol = repo / "notebooks" / f"mkfigs_output_{ENAME}"
    ofol.rename(tmp_path / "previous-output")
    ofol.mkdir()
    _run_pushit(["--skip-figshare"])
    assert f"| `{stem}` | {row_status} |" in index.read_text()
    assert "[Last successful figures]" in index.read_text()

    capsys.readouterr()
    _run_pushit(["--check-figshare-integrity"])
    assert "all 2 file(s) present and correct" in capsys.readouterr().out
    with patch.object(pushit, "_check_figshare_urls", return_value=True):
        _run_pushit(["--check-figshare-upload"])
    assert f"documentation/docs/pages/experiments/{ENAME}/recipe_statuses.json" in capsys.readouterr().out

    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "recovery", name=stem)))
    _run_pushit(["--skip-figshare"])
    assert f"| `{stem}` | ✅ Yes |" in index.read_text()
    assert json.loads((exp / "recipe_statuses.json").read_text()) == {}


@pytest.mark.parametrize("restored", [False, True], ids=["clean-output", "restored"])
def test_recipe_status_update_keeps_published_notebook(
    patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys, restored,
):
    repo = patch_repo_paths
    ofol = _notebook_output(repo)
    (ofol / "mkmd" / "SST.md").write_text(f"![SST](/assets/experiments/{ENAME}/SST_01.png)\n")
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "first", name="recipe_demo")))
    _run_pushit([])

    pages = repo / "documentation" / "docs" / "pages"
    exp = pages / "experiments" / ENAME
    summary = (exp / "SST.md").read_bytes()
    saved_url = json.loads((exp / "notebooks_urls.json").read_text())["SST"]
    previous = ofol.rename(tmp_path / "previous-output")
    if restored:
        (ofol / "mkmd").mkdir(parents=True)
        (ofol / "SST_rendered.ipynb").write_bytes((previous / "SST_rendered.ipynb").read_bytes())
        (ofol / "mkmd" / "SST.md").write_bytes(summary)

    failed = make_run_dir(tmp_path / "rerun", name="recipe_demo", success=False)
    _ingest(repo, "--run-dir", str(failed))
    capsys.readouterr()
    _run_pushit([])
    assert "Uploading to Figshare" not in capsys.readouterr().out
    assert (exp / "SST.md").read_bytes() == summary
    assert json.loads((exp / "notebooks_urls.json").read_text())["SST"] == saved_url
    index = (pages / "index.md").read_text()
    assert "| `SST` | ✅ Yes (earlier run) |" in index
    assert "| `MLD` | ⏭ Not run |" in index
    assert "| `recipe_demo` | ❌ No |" in index
    assert "[Last successful figures]" in index
    assert "SST" in _nav(repo)

    _run_pushit(["--check-figshare-integrity"])
    assert "all 4 file(s) present and correct" in capsys.readouterr().out

    # A later render may only have the saved status, without the failed run marker.
    ofol.rename(tmp_path / "rerun-output")
    ofol.mkdir()
    _run_pushit(["--skip-figshare"])
    assert "SST" in _nav(repo)
    assert "| `recipe_demo` | ❌ No |" in (pages / "index.md").read_text()

    article_id = next(iter(fake_figshare._articles))
    fake_figshare.seed_file(article_id, "unlinked.png", b"other")
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity"])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "EXTRA     unlinked.png" in out
    assert "EXTRA     SST" not in out


def test_first_failed_recipe_is_reported_without_last_good_links(
    patch_repo_paths, tmp_path, fake_figshare, figshare_token, capsys,
):
    repo = patch_repo_paths
    _ingest(repo, "--run-dir", str(make_run_dir(tmp_path / "run", name="recipe_bad", success=False)))
    pages = repo / "documentation" / "docs" / "pages"
    index = pages / "index.md"
    before = index.read_bytes()

    _run_pushit(["--dry-run"])
    assert index.read_bytes() == before
    assert not (pages / "experiments" / ENAME).exists()

    capsys.readouterr()
    _run_pushit([])
    assert "| `recipe_bad` | ❌ No |" in index.read_text()
    assert "Last successful figures" not in index.read_text()
    assert pushit.RECIPES_CATEGORY not in _nav(repo)
    assert "No new figures or provenance to upload" in capsys.readouterr().out
    assert not fake_figshare._articles


def test_notebook_only_repos_are_unchanged(patch_repo_paths):
    repo = patch_repo_paths
    _notebook_output(repo)
    _run_pushit(["--skip-figshare"])
    index = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    assert "| Notebook |" in index and "Notebook / recipe" not in index and "[Recipe]" not in index
    assert pushit.RECIPES_CATEGORY not in _nav(repo)


def test_recipes_get_their_own_section_before_miscellaneous():
    from datetime import datetime, timezone
    cats = {"Sea ice": ["SeaIce_area"], "Miscellaneous": ["odd"]}
    _, md = pushit.build_run_summary(
        "e", "/x.json", ok_nbs=["SeaIce_area", "zz_recipe", "odd", "a_recipe"], failed_nbs=[], not_run_nbs=[],
        prev_committed_nbs=[], run_time=datetime(2026, 1, 1, tzinfo=timezone.utc), categories=cats,
        recipes={"zz_recipe", "a_recipe"})
    heads = [line for line in md.splitlines() if line.startswith("### ")]
    assert [h.split(" {")[0] for h in heads] == ["### Sea ice", f"### {pushit.RECIPES_CATEGORY}", "### Miscellaneous"]
    section = md[md.index(f"### {pushit.RECIPES_CATEGORY}"):md.index("### Miscellaneous")]
    assert section.index("`a_recipe`") < section.index("`zz_recipe`") and "`odd`" not in section


def test_nav_regrouping_replaces_an_old_recipes_group(patch_repo_paths):
    pushit.update_mkdocs_nav(ENAME, ["SST", "demo"], recipes={"demo"})
    pushit.update_mkdocs_nav(ENAME, ["SST", "demo"], recipes={"demo"})
    nav = yaml.safe_load((patch_repo_paths / "documentation" / "mkdocs.yml").read_text())["nav"]
    assert sum(1 for i in nav if pushit.RECIPES_CATEGORY in i) == 1


def test_group_recipes_by_category_orders_and_collects_unlisted(capsys):
    cats = {"B group": ["r2", "r1"], "A group": ["r1", "r3"], "Empty": ["missing"]}
    got = pushit.group_recipes_by_category(["r3", "r1", "x", "r2"], cats, warn=True)
    assert got == {"B group": ["r1", "r2"], "A group": ["r3"], pushit.UNCATEGORISED_RECIPES: ["x"]}
    assert "'x' is not in RECIPE_CATEGORIES" in capsys.readouterr().out
    assert pushit.group_recipes_by_category(["b", "a"], {}) == {pushit.RECIPES_CATEGORY: ["a", "b"]}
    assert pushit.group_recipes_by_category([], {"A": ["a"]}) == {}


def test_recipe_categories_make_subheadings_in_the_recipes_section():
    from datetime import datetime, timezone
    _, md = pushit.build_run_summary(
        "e", "/x.json", ok_nbs=["nb", "r_flux", "r_ts", "r_new"], failed_nbs=[], not_run_nbs=[],
        prev_committed_nbs=[], run_time=datetime(2026, 1, 1, tzinfo=timezone.utc),
        recipes={"r_flux", "r_ts", "r_new"}, recipe_categories={"Fluxes": ["r_flux"], "T and S": ["r_ts"]})
    section = md[md.index(f"### {pushit.RECIPES_CATEGORY}"):md.index("- **ESM datastore")]
    subs = [line.split(" {")[0] for line in section.splitlines() if line.startswith("#### ")]
    assert subs == ["#### Fluxes", "#### T and S", f"#### {pushit.UNCATEGORISED_RECIPES}"]
    assert section.index("`r_flux`") < section.index("#### T and S") < section.index("`r_ts`")
    assert "`nb`" not in section
    assert f"[{pushit.RECIPES_CATEGORY}](#cat-esmvaltool-recipes) (3)" in md
    assert '{id="cat-recipes-fluxes"}' in md


def test_recipe_categories_nest_the_nav_group(patch_repo_paths):
    pushit.update_mkdocs_nav(ENAME, ["SST", "a", "b"], recipes={"a", "b"}, recipe_categories={"Group B": ["b"]})
    nav = yaml.safe_load((patch_repo_paths / "documentation" / "mkdocs.yml").read_text())["nav"]
    group = next(i for i in nav if pushit.RECIPES_CATEGORY in i)[pushit.RECIPES_CATEGORY]
    assert group == [{"Group B": [_recipe_nav("b")]}, {pushit.UNCATEGORISED_RECIPES: [_recipe_nav("a")]}]


def test_figshare_png_ownership_counts_recipe_markers(tmp_path):
    """A recipe whose name starts with another recipe's must not have its PNGs uploaded under the shorter name."""
    from mkfigs.configdoc import FigshareUploader
    ofol = tmp_path / "out"
    mkmd = ofol / "mkmd"
    mkmd.mkdir(parents=True)
    for stem in ("rec", "rec_long"):
        recipes.write_marker(ofol, stem, {"status": "passed"})
        make_png(mkmd / f"{stem}_01.png")
    up = FigshareUploader.__new__(FigshareUploader)
    up.mdfol, up._manifest = str(mkmd), {}
    with patch.object(FigshareUploader, "_get_or_create_article", return_value=1), \
         patch.object(FigshareUploader, "_upload_file", side_effect=lambda a, p: p), \
         patch.object(FigshareUploader, "_save_manifest"):
        assert list(up.upload_pngs_for_notebook("rec")) == ["rec_01.png"]
