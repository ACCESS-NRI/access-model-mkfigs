"""Integration tests for mkfigs.pushit.main() and its two check modes.

These exercise the full pushit.py flow (notebook classification -> Figshare
upload -> docs-tree copy -> mkdocs.yml nav update -> pages/index.md update)
against fake_paper_repo + fake_figshare, with pushit's own subprocess calls
(jupyter nbconvert) stubbed out so the test needs neither jupyter nor a
network connection installed to run.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mkfigs import pushit

from .conftest import make_png, make_rendered_notebook


def _seed_notebook_outputs(repo: Path, ename: str, notebooks: list[str]):
    """Populate mkfigs_output_<ename>/ as if mkfigs-run had already
    executed successfully for each notebook in *notebooks*.
    """
    ofol = repo / "notebooks" / f"mkfigs_output_{ename}"
    mdfol = ofol / "mkmd"
    mdfol.mkdir(parents=True)
    for nb in notebooks:
        make_rendered_notebook(ofol / f"{nb}_rendered.ipynb")
        make_png(mdfol / f"{nb}_01.png")
        (mdfol / f"{nb}.md").write_text(
            f"# {nb}\n\n![fig](/assets/experiments/{ename}/{nb}_01.png)\n"
        )
    return ofol, mdfol


def _run_pushit(args, no_subprocess=True):
    """Invoke pushit.main() with a fake argv, stubbing subprocess.run by default."""
    with patch.object(sys, "argv", ["mkfigs-pushit", *args]):
        if no_subprocess:
            with patch.object(pushit.subprocess, "run") as mock_run:
                pushit.main()
                return mock_run
        pushit.main()


# ---------------------------------------------------------------------------
# --dry-run: must not touch the filesystem or Figshare at all
# ---------------------------------------------------------------------------

def test_dry_run_writes_nothing_and_never_calls_figshare(patch_repo_paths, fake_figshare):
    """--dry-run should leave everything untouched and never touch Figshare."""
    repo = patch_repo_paths
    _seed_notebook_outputs(repo, "test_experiment_01", ["SST", "MLD"])

    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / "test_experiment_01"
    # reading in yml and markdown to make sure they don't change ...
    mkdocs_before = (repo / "documentation" / "mkdocs.yml").read_text()
    index_before = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()

    _run_pushit(["--dry-run"])

    assert not exp_docs.exists()  # nothing copied into the docs tree

    #making sure they haven't changed...
    assert (repo / "documentation" / "mkdocs.yml").read_text() == mkdocs_before
    assert (repo / "documentation" / "docs" / "pages" / "index.md").read_text() == index_before
    assert fake_figshare.deleted_file_ids == []
    for aid in fake_figshare._articles:  # nothing created either
        pass
    assert fake_figshare._articles == {}


# ---------------------------------------------------------------------------
# --skip-figshare: docs tree updates, but Figshare is never contacted
# ---------------------------------------------------------------------------

def test_skip_figshare_copies_docs_but_uploads_nothing(patch_repo_paths, fake_figshare, figshare_token):
    """--skip-figshare should copy docs but never create a Figshare article."""
    repo = patch_repo_paths
    _seed_notebook_outputs(repo, "test_experiment_01", ["SST"])

    # this will copy the
    # SST_rendered.ipynb  ->  notebooks/SST.ipynb  (outputs stripped for git)
    # mkmd/SST.md  ->  documentation/docs/pages/experiments/test_experiment_01/SST.md
    # etc
    _run_pushit(["--skip-figshare"])

    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / "test_experiment_01"
    #check markdown file created and read in JSON...
    assert (exp_docs / "SST.md").exists()
    urls = json.loads((exp_docs / "notebooks_urls.json").read_text())

    #no figshare data uploaded?
    assert {k: v for k, v in urls.items() if not k.startswith("_")} == {}
    assert fake_figshare._articles == {}  # no article was ever created


# ---------------------------------------------------------------------------
# Full run: upload + docs tree + nav + index.md, end to end against the fake
# ---------------------------------------------------------------------------

def test_full_run_uploads_and_builds_docs_tree(patch_repo_paths, fake_figshare, figshare_token):
    """The full happy path end to end: upload, docs tree, nav, index.md."""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    _seed_notebook_outputs(repo, ename, ["SST", "MLD"])

    mock_run = _run_pushit([])

    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename

    # Per-notebook markdown copied into the docs tree
    assert (exp_docs / "SST.md").exists()
    assert (exp_docs / "MLD.md").exists()

    # notebooks_urls.json has a real figshare URL for each notebook
    urls = json.loads((exp_docs / "notebooks_urls.json").read_text())
    assert urls["SST"].startswith("https://ndownloader.figshare.com/files/")
    assert urls["MLD"].startswith("https://ndownloader.figshare.com/files/")

    # image URL was rewritten in the copied markdown (not left as a local path)
    assert "/assets/experiments/" not in (exp_docs / "SST.md").read_text()

    # mkdocs.yml nav grew a Summary + Notebook entry per notebook
    mkdocs_yml = (repo / "documentation" / "mkdocs.yml").read_text()
    assert "SST" in mkdocs_yml and "MLD" in mkdocs_yml

    # pages/index.md has an experiment block for this run
    index_md = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    assert f"<!-- experiment:{ename} -->" in index_md

    # has added the run log to the landing page
    assert "SST" in index_md and "MLD" in index_md

    # rendered notebooks copied back into notebooks/, and nbconvert was
    # invoked to strip outputs from that copy (stubbed, so just check the call)
    assert (repo / "notebooks" / "SST.ipynb").exists()
    nbconvert_calls = [c for c in mock_run.call_args_list if "nbconvert" in c.args[0]]
    # nbconvert_calls
    # the mock library keeps a record of what was called, so we can make sure that it was called here for each notebook
    assert len(nbconvert_calls) == 2  # once per successful notebook


def test_partial_run_records_failed_notebook_alongside_a_success(
    patch_repo_paths, fake_figshare, figshare_token
):
    """SST renders but produces neither PNGs nor markdown (FAILED, per
    pushit's own "rendered.ipynb existing doesn't mean success" rule);
    MLD succeeds fully. FAILED only shows up in index.md at all when the
    same experiment also has at least one OK/PREV-COMMITTED notebook --
    see test_all_failed_run_writes_no_index_update for the other half of
    that boundary.
    """
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol = repo / "notebooks" / f"mkfigs_output_{ename}"
    mdfol = ofol / "mkmd"
    mdfol.mkdir(parents=True)
    make_rendered_notebook(ofol / "SST_rendered.ipynb")  # no PNGs, no .md -> FAILED
    make_rendered_notebook(ofol / "MLD_rendered.ipynb")
    make_png(mdfol / "MLD_01.png")
    (mdfol / "MLD.md").write_text(f"# MLD\n\n![fig](/assets/experiments/{ename}/MLD_01.png)\n")

    _run_pushit([])

    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    index_md = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    assert "| `SST` | ❌ No |" in index_md
    assert not (exp_docs / "SST.md").exists()
    assert (exp_docs / "MLD.md").exists()


def test_all_failed_run_writes_no_index_update(patch_repo_paths, fake_figshare, figshare_token):
    """Characterization test for a real control-flow gap: main() returns
    right after printing the run summary, BEFORE update_top_index() is
    ever called, whenever there are no OK/PREV-COMMITTED notebooks --
    see the `if not ok_nbs and not prev_committed_nbs: ... return` guard
    in pushit.main(). Concretely: an experiment where every notebook
    fails (or the run never happened) leaves NO trace at all in
    pages/index.md -- not even a "this failed" marker -- because that
    guard fires before the FAILED/NOT RUN block would otherwise be
    written. Worth a product decision (silence vs. visible failure); this
    test just pins down what happens today so a future change here is a
    deliberate choice, not an accidental regression.
    """
    repo = patch_repo_paths
    index_before = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    #note the above repo folder contains a mkfigs.sh with
    #array=(
    # SST
    # MLD
    #  )

    _run_pushit([])  # mkfigs.sh lists SST + MLD; neither has any output at all

    index_after = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    # we may want to change this behaviour later... (practically I guess it's unlikley to happen though)
    assert index_after == index_before
    assert fake_figshare._articles == {}


# ---------------------------------------------------------------------------
# --check-figshare-integrity: private-state verification BEFORE publishing
# ---------------------------------------------------------------------------

def test_check_figshare_integrity_passes_when_everything_matches(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """Everything present and matching on figshare should be reported as safe to publish."""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, mdfol = _seed_notebook_outputs(repo, ename, ["SST", "MLD"])

    uploader = pushit.FigshareUploader(figshare_token, ename, str(mdfol))

    # example via the debugger
    # import pdb;pdb.set_trace()
    # pp vars(uploader)
    # {'_manifest': {'article_id_test_experiment_01': 1000},
    #  '_manifest_path': '/tmp/pytest-of-narky/pytest-4/test_check_figshare_integrity_0/paper-repo/notebooks/mkfigs_output_test_experiment_01/mkmd/figshare_manifest.json',
    #  'article_title': 'ACCESS-OM3 evaluation figures – test_experiment_01',
    #  'experiment': 'test_experiment_01',
    #  'mdfol': '/tmp/pytest-of-narky/pytest-4/test_check_figshare_integrity_0/paper-repo/notebooks/mkfigs_output_test_experiment_01/mkmd',
    #  'token': 'fake-token-for-tests'}

    article_id = uploader._get_or_create_article()
    for nb in ["SST", "MLD"]:
        fake_figshare.seed_file(article_id, f"{nb}_rendered.ipynb",
                                 (ofol / f"{nb}_rendered.ipynb").read_bytes())
        fake_figshare.seed_file(article_id, f"{nb}_01.png",
                                 (mdfol / f"{nb}_01.png").read_bytes())

    # worth doing a `pp vars(fake_figshare)` if interested.

    _run_pushit(["--check-figshare-integrity"])  # must not raise/exit

    out = capsys.readouterr().out

    assert "safe to publish" in out.lower()


def test_check_figshare_integrity_exits_nonzero_on_missing_file(
    patch_repo_paths, fake_figshare, figshare_token
):
    """A missing expected file should exit non-zero, not pass as safe to publish. Here, we "upload" a notebook but not the image"""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, mdfol = _seed_notebook_outputs(repo, ename, ["SST"])

    uploader = pushit.FigshareUploader(figshare_token, ename, str(mdfol))
    article_id = uploader._get_or_create_article()
    # Only the notebook was uploaded -- the PNG is "missing" on Figshare.
    fake_figshare.seed_file(article_id, "SST_rendered.ipynb",
                             (ofol / "SST_rendered.ipynb").read_bytes())

    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity"])
    assert exc.value.code != 0


def test_check_figshare_integrity_flags_but_does_not_autodelete_duplicates_without_flag(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """Duplicates are reported, not deleted, unless --fix-duplicates is passed."""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, mdfol = _seed_notebook_outputs(repo, ename, ["SST"])

    uploader = pushit.FigshareUploader(figshare_token, ename, str(mdfol))
    article_id = uploader._get_or_create_article()
    nb_bytes = (ofol / "SST_rendered.ipynb").read_bytes()

    # these two completed
    fake_figshare.seed_file(article_id, "SST_rendered.ipynb", nb_bytes)
    fake_figshare.seed_file(article_id, "SST_01.png", (mdfol / "SST_01.png").read_bytes())

    # this was started but never completed
    stub_id = fake_figshare.seed_file(article_id, "SST_01.png", b"", status="created")

    with pytest.raises(SystemExit):
        _run_pushit(["--check-figshare-integrity"])  # no --fix-duplicates

    assert stub_id not in fake_figshare.deleted_file_ids  # reported, not deleted

    with pytest.raises(SystemExit):
        _run_pushit(["--check-figshare-integrity", "--fix-duplicates"])

    # import pdb;pdb.set_trace()
    # running pp vars(fake_figshare) before/after the pushit's; one can see that the stub is deleted

    # This same invocation still exits non-zero (dup_report reflects what
    # was found in this run's snapshot, taken before the deletion), but
    # the stub is now actually gone -- a follow-up run of
    # --check-figshare-integrity (without --fix-duplicates even) would
    # find no duplicates left to report.

    assert stub_id in fake_figshare.deleted_file_ids


def test_check_figshare_integrity_dry_run_does_not_delete_duplicates(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """Dry-run reports deletable duplicates without sending a DELETE request."""
    ename = "test_experiment_01"
    ofol, mdfol = _seed_notebook_outputs(patch_repo_paths, ename, ["SST"])
    uploader = pushit.FigshareUploader(figshare_token, ename, str(mdfol))
    article_id = uploader._get_or_create_article()
    fake_figshare.seed_file(
        article_id, "SST_rendered.ipynb", (ofol / "SST_rendered.ipynb").read_bytes()
    )
    fake_figshare.seed_file(
        article_id, "SST_01.png", (mdfol / "SST_01.png").read_bytes()
    )
    stub_id = fake_figshare.seed_file(article_id, "SST_01.png", b"", status="created")

    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity", "--fix-duplicates", "--dry-run"])

    assert exc.value.code == 1
    assert fake_figshare.deleted_file_ids == []
    out = capsys.readouterr().out
    assert "DUP-STUB" in out
    assert f"would delete id {stub_id} (dry run)" in out


# ---------------------------------------------------------------------------
# --check-figshare-upload: public-reachability check + git command printout
# ---------------------------------------------------------------------------

def test_check_figshare_upload_fails_when_url_not_yet_public(patch_repo_paths, figshare_token):
    """An unreachable (unpublished) URL should exit non-zero."""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    exp_docs.mkdir(parents=True)
    (exp_docs / "notebooks_urls.json").write_text(json.dumps({
        "SST": "https://ndownloader.figshare.com/files/999",
    }))

    import urllib.error

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

    with patch("urllib.request.urlopen", fake_urlopen):
        with pytest.raises(SystemExit) as exc:
            _run_pushit(["--check-figshare-upload", "--ename", ename])
    assert exc.value.code != 0


def test_check_figshare_upload_succeeds_and_prints_git_commands(
    patch_repo_paths, figshare_token, capsys
):
    """A reachable URL should print the actual git commit/tag commands to run."""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol = repo / "notebooks" / f"mkfigs_output_{ename}"
    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    ofol.mkdir(parents=True)
    exp_docs.mkdir(parents=True)
    make_rendered_notebook(ofol / "SST_rendered.ipynb")
    (exp_docs / "SST.md").write_text("# SST\n")
    (exp_docs / "notebooks_urls.json").write_text(json.dumps({
        "SST": "https://ndownloader.figshare.com/files/999",
    }))

    def fake_urlopen(req, timeout=None):
        class _Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return _Resp()

    with patch("urllib.request.urlopen", fake_urlopen):
        _run_pushit(["--check-figshare-upload", "--ename", ename])

    out = capsys.readouterr().out
    #print(out)
    assert "git commit" in out
    assert "git tag" in out
    assert "notebooks/SST.ipynb" in out


def test_dry_run_reports_correct_message(patch_repo_paths, fake_figshare, capsys):
    repo = patch_repo_paths
    _seed_notebook_outputs(repo, "test_experiment_01", ["SST"])

    _run_pushit(["--dry-run"])

    output = capsys.readouterr().out

    assert "DRY RUN complete" in output
    assert "No files uploaded or copied" in output
    assert "Files uploaded to Figshare and copied" not in output
    assert "Go to Figshare and PUBLISH" not in output
    assert fake_figshare._articles == {}


def test_skip_figshare_reports_correct_message(patch_repo_paths, fake_figshare, capsys):
    repo = patch_repo_paths
    _seed_notebook_outputs(repo, "test_experiment_01", ["SST"])

    _run_pushit(["--skip-figshare"])

    output = capsys.readouterr().out
    assert "Documentation updated locally" in output
    assert "Figshare upload skipped" in output
    assert "Files uploaded to Figshare" not in output
    assert "Go to Figshare and PUBLISH" not in output
    assert fake_figshare._articles == {}


def _seed_rerun(repo, fake_figshare, figshare_token, ename):
    """SST re-rendered this run; MLD published earlier, so its files are on
    Figshare and linked from the docs pages, but are not in the local output."""
    ofol, mdfol = _seed_notebook_outputs(repo, ename, ["SST"])
    uploader = pushit.FigshareUploader(figshare_token, ename, str(mdfol))
    article_id = uploader._get_or_create_article()
    fake_figshare.seed_file(article_id, "SST_rendered.ipynb",
                            (ofol / "SST_rendered.ipynb").read_bytes())
    fake_figshare.seed_file(article_id, "SST_01.png", (mdfol / "SST_01.png").read_bytes())
    nb_id = fake_figshare.seed_file(article_id, "MLD_rendered.ipynb", b"old notebook")
    png_id = fake_figshare.seed_file(article_id, "MLD_01.png", b"old png")

    docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "notebooks_urls.json").write_text(json.dumps({
        "MLD": f"https://ndownloader.figshare.com/files/{nb_id}",
        "_run_times": {"MLD": "2026-07-28 03:13 UTC"},
    }))
    (docs / "MLD.md").write_text(
        f"# MLD\n\n![fig](https://ndownloader.figshare.com/files/{png_id})\n"
    )
    return article_id


def test_check_figshare_integrity_rerun_accepts_files_linked_from_docs(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """After mkfigs.restore, earlier renders' files that the docs still link
    to are expected on the article, not EXTRA."""
    _seed_rerun(patch_repo_paths, fake_figshare, figshare_token, "test_experiment_01")

    _run_pushit(["--check-figshare-integrity"])  # must not exit

    out = capsys.readouterr().out
    assert "EXTRA" not in out
    assert "KEPT      2 file(s)" in out
    assert "safe to publish" in out.lower()


def test_check_figshare_integrity_rerun_still_flags_unlinked_files(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """A file no docs page links to is still a real extra."""
    article_id = _seed_rerun(patch_repo_paths, fake_figshare, figshare_token, "test_experiment_01")
    fake_figshare.seed_file(article_id, "Orphan_01.png", b"orphan")

    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity"])
    assert exc.value.code != 0
    out = capsys.readouterr().out
    assert "EXTRA     Orphan_01.png" in out
    assert "MLD_01.png" not in out


def test_check_figshare_integrity_rerun_names_kept_notebooks(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """The KEPT line says which notebooks the earlier-render files belong to."""
    _seed_rerun(patch_repo_paths, fake_figshare, figshare_token, "test_experiment_01")

    _run_pushit(["--check-figshare-integrity"])

    out = capsys.readouterr().out
    assert "earlier renders of 1 notebook(s)" in out
    assert out.rstrip().endswith("2 kept from earlier renders, no duplicates. Safe to publish.")
    kept_line = next(line for line in out.splitlines() if line.lstrip().startswith("KEPT"))
    assert kept_line.endswith(": MLD")


def test_check_figshare_integrity_rerun_flags_unlinked_copy_of_kept_file(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """Files are judged by id: a second, unlinked copy of a kept file is EXTRA,
    even though a linked file with the same name exists."""
    article_id = _seed_rerun(patch_repo_paths, fake_figshare, figshare_token, "test_experiment_01")
    orphan_id = fake_figshare.seed_file(article_id, "MLD_01.png", b"interrupted re-upload")

    with pytest.raises(SystemExit) as exc:
        _run_pushit(["--check-figshare-integrity"])
    assert exc.value.code != 0
    out = capsys.readouterr().out
    assert f"EXTRA     MLD_01.png  (id {orphan_id}:" in out
    assert "KEPT      2 file(s)" in out


def test_check_figshare_integrity_notes_missing_docs_links(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """Without any docs links (e.g. the docs pages are not in this checkout),
    earlier renders' files stay EXTRA and the output says why."""
    ename = "test_experiment_01"
    _seed_rerun(patch_repo_paths, fake_figshare, figshare_token, ename)
    docs = patch_repo_paths / "documentation" / "docs" / "pages" / "experiments" / ename
    for f in docs.iterdir():
        f.unlink()

    with pytest.raises(SystemExit):
        _run_pushit(["--check-figshare-integrity"])
    out = capsys.readouterr().out
    assert "EXTRA     MLD_01.png" in out
    assert "NOTE      no Figshare links found" in out


def test_check_figshare_integrity_rerun_tolerates_bad_notebooks_urls_json(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """A malformed notebooks_urls.json is skipped; image links in the .md
    pages still count, so only the notebook file is reported."""
    ename = "test_experiment_01"
    _seed_rerun(patch_repo_paths, fake_figshare, figshare_token, ename)
    docs = patch_repo_paths / "documentation" / "docs" / "pages" / "experiments" / ename
    (docs / "notebooks_urls.json").write_text("{not json")

    with pytest.raises(SystemExit):
        _run_pushit(["--check-figshare-integrity"])
    out = capsys.readouterr().out
    assert "EXTRA     MLD_rendered.ipynb" in out
    assert "KEPT      1 file(s)" in out
