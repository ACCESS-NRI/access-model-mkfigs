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

from .conftest import (
    make_interrupted_papermill_notebook,
    make_papermill_notebook,
    make_png,
    make_rendered_notebook,
)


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


# ---------------------------------------------------------------------------
# Run success is read from the rendered notebook, not inferred from outputs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs, expected", [
    ({}, None),
    ({"error": (1, "ValueError", "boom")}, "In [2] ValueError: boom"),
    ({"error": (1, "SystemExit", "0")}, None),  # deliberate early exit; papermill exits 0
    ({"error": (1, "SystemExit", "1")}, "In [2] SystemExit: 1"),
    ({"n_ran": 1}, "2 code cell(s) never ran"),  # kernel died: no error output at all
    ({"finished": False}, "did not finish"),  # job killed: no end_time
])
def test_notebook_execution_error_follows_papermill_record(tmp_path, kwargs, expected):
    """Each papermill outcome maps to OK (None) or a one-line FAILED reason."""
    rendered = tmp_path / "SST_rendered.ipynb"
    make_papermill_notebook(rendered, **kwargs)
    reason = pushit.notebook_execution_error(rendered)
    if expected is None:
        assert reason is None
    else:
        assert expected in reason


def test_notebook_execution_error_skip_execution_and_unreadable(tmp_path):
    """A cell nbclient skips by tag is not "never ran"; a truncated file is a failure."""
    skipped = tmp_path / "skip_rendered.ipynb"
    make_papermill_notebook(skipped, n_ran=2)
    nb = json.loads(skipped.read_text())
    nb["cells"][2]["metadata"]["tags"] = ["skip-execution"]
    skipped.write_text(json.dumps(nb))
    assert pushit.notebook_execution_error(skipped) is None

    truncated = tmp_path / "trunc_rendered.ipynb"
    truncated.write_text('{"cells": [')
    assert "unreadable" in pushit.notebook_execution_error(truncated)


@pytest.mark.parametrize("completed", [False, True], ids=["interrupted", "completed"])
def test_notebook_execution_error_checks_final_cell_completion(tmp_path, completed):
    """An execution count and papermill end time do not prove completion."""
    rendered = tmp_path / "MLD_rendered.ipynb"
    make_interrupted_papermill_notebook(rendered)
    if completed:
        nb = json.loads(rendered.read_text())
        nb["cells"][-1]["metadata"]["execution"].update({
            "shell.execute_reply": "2026-11-03T00:02:00Z",
            "iopub.status.idle": "2026-11-03T00:02:00Z",
        })
        rendered.write_text(json.dumps(nb))

    reason = pushit.notebook_execution_error(rendered)

    if completed:
        assert reason is None
    else:
        assert reason is not None, "The final cell started but never finished"


def test_interrupted_final_cell_does_not_publish_partial_outputs(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """A kernel death after saving figures must not publish those figures."""
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, _ = _seed_notebook_outputs(repo, ename, ["SST", "MLD"])
    make_interrupted_papermill_notebook(ofol / "MLD_rendered.ipynb")

    _run_pushit([])

    uploaded = {
        f["name"] for aid in fake_figshare._articles for f in fake_figshare.files_for(aid)
    }
    assert "SST_rendered.ipynb" in uploaded
    assert "SST_01.png" in uploaded
    assert not any(name.startswith("MLD") for name in uploaded), uploaded

    out = capsys.readouterr().out
    assert "FAILED  (execution error)" in out
    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    assert not (exp_docs / "MLD.md").exists()
    assert not (repo / "notebooks" / "MLD.ipynb").exists()
    assert f"{ename}/MLD.md" not in (repo / "documentation" / "mkdocs.yml").read_text()


@pytest.mark.parametrize("exit_value", ["", "0"], ids=["exit", "exit-zero"])
def test_clean_exit_only_exempts_its_own_error(tmp_path, exit_value):
    rendered = tmp_path / "MLD_rendered.ipynb"
    make_papermill_notebook(rendered, error=(1, "SystemExit", exit_value))
    assert pushit.notebook_execution_error(rendered) is None

    nb = json.loads(rendered.read_text())
    # A raises-exception cell can let execution continue after SystemExit.
    nb["cells"][1]["metadata"]["tags"] = ["raises-exception"]
    last = nb["cells"][2]
    last["execution_count"] = 3
    last["metadata"]["papermill"]["exception"] = True
    rendered.write_text(json.dumps(nb))
    assert pushit.notebook_execution_error(rendered) == "In [3] raised an exception"

    last["outputs"] = [{"output_type": "error", "ename": "ValueError", "evalue": "later error"}]
    rendered.write_text(json.dumps(nb))
    assert pushit.notebook_execution_error(rendered) == "In [3] ValueError: later error"


@pytest.mark.parametrize("tagged", [True, False], ids=["allowed-exit", "later-cell-started"])
def test_kernel_death_before_count_after_allowed_exit(tmp_path, tagged):
    rendered = tmp_path / "MLD_rendered.ipynb"
    make_papermill_notebook(rendered, error=(1, "SystemExit", "0"))
    nb = json.loads(rendered.read_text())
    if tagged:
        nb["cells"][1]["metadata"]["tags"] = ["raises-exception"]
        nb["cells"][2]["metadata"]["execution"] = {"iopub.status.busy": "2026-11-03T00:02:00Z"}
    else:
        nb["cells"][2]["metadata"]["papermill"]["start_time"] = "2026-11-03T00:02:00"
    rendered.write_text(json.dumps(nb))

    assert pushit.notebook_execution_error(rendered) is not None


def test_error_after_clean_exit_is_not_published(patch_repo_paths, fake_figshare, figshare_token, capsys):
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, _ = _seed_notebook_outputs(repo, ename, ["SST", "MLD"])
    rendered = ofol / "MLD_rendered.ipynb"
    make_papermill_notebook(rendered, error=(2, "ValueError", "after intentional exit"))
    nb = json.loads(rendered.read_text())
    earlier = nb["cells"][1]
    earlier["metadata"]["tags"] = ["raises-exception"]
    earlier["outputs"] = [{"output_type": "error", "ename": "SystemExit", "evalue": "0"}]
    rendered.write_text(json.dumps(nb))

    _run_pushit([])

    assert "In [3] ValueError: after intentional exit" in capsys.readouterr().out
    uploaded = {f["name"] for aid in fake_figshare._articles for f in fake_figshare.files_for(aid)}
    assert uploaded == {"SST_01.png", "SST_rendered.ipynb"}
    _run_pushit(["--check-figshare-integrity"])
    assert "all 2 file(s) present and correct" in capsys.readouterr().out

    # A prior MLD page must not put this failed render into the suggested git add.
    docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    (docs / "MLD.md").write_text("# Previous MLD render\n")
    with patch.object(pushit, "_check_figshare_urls", return_value=True):
        _run_pushit(["--check-figshare-upload"])
    commands = capsys.readouterr().out
    assert "notebooks/SST.ipynb" in commands
    assert "notebooks/MLD.ipynb" not in commands


def test_notebook_that_errors_after_saving_figures_is_failed_not_uploaded(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """MLD saves a PNG and its markdown, then raises. Those partial outputs
    used to make it OK (uploaded, copied, in the nav). It must be FAILED with
    nothing of it published, while SST, which ran cleanly, is unaffected.
    """
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, _ = _seed_notebook_outputs(repo, ename, ["SST", "MLD"])
    make_papermill_notebook(ofol / "MLD_rendered.ipynb", error=(1, "ValueError", "boom after figure 1"))

    _run_pushit([])

    out = capsys.readouterr().out
    assert "FAILED  (execution error)" in out
    assert "In [2] ValueError: boom after figure 1" in out

    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    index_md = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    assert "| `MLD` | ❌ No |" in index_md
    assert "| `SST` | ✅ Yes |" in index_md
    assert not (exp_docs / "MLD.md").exists()
    assert not (repo / "notebooks" / "MLD.ipynb").exists()
    urls = json.loads((exp_docs / "notebooks_urls.json").read_text())
    assert "SST" in urls and "MLD" not in urls
    assert "MLD" not in urls["_run_times"]
    uploaded = {f["name"] for aid in fake_figshare._articles for f in fake_figshare.files_for(aid)}
    assert "SST_rendered.ipynb" in uploaded
    assert not any(name.startswith("MLD") for name in uploaded)
    assert f"{ename}/MLD.md" not in (repo / "documentation" / "mkdocs.yml").read_text()


def test_rerun_failure_of_published_notebook_is_failed_not_prev_committed(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """MLD is already published (in notebooks_urls.json) and errors on re-run
    before saving any new PNG. That used to show as PREV COMMITTED, hiding the
    failure; it is now FAILED, and its published URL is kept, not dropped.
    """
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, _ = _seed_notebook_outputs(repo, ename, ["SST"])
    make_papermill_notebook(ofol / "MLD_rendered.ipynb", error=(0, "KeyError", "'thetao'"))
    exp_docs = repo / "documentation" / "docs" / "pages" / "experiments" / ename
    exp_docs.mkdir(parents=True)
    old_url = "https://ndownloader.figshare.com/files/4242"
    (exp_docs / "notebooks_urls.json").write_text(json.dumps({"MLD": old_url}))

    _run_pushit(["--skip-figshare"])

    out = capsys.readouterr().out
    assert "OK: 1   FAILED: 1   NOT RUN: 0   PREV COMMITTED: 0" in out
    index_md = (repo / "documentation" / "docs" / "pages" / "index.md").read_text()
    assert "| `MLD` | ❌ No |" in index_md
    assert json.loads((exp_docs / "notebooks_urls.json").read_text())["MLD"] == old_url


def test_check_figshare_integrity_skips_failed_notebook(
    patch_repo_paths, fake_figshare, figshare_token, capsys
):
    """pushit never uploads a FAILED notebook, so the integrity check must not
    then expect its partial PNG and report it MISSING.
    """
    repo = patch_repo_paths
    ename = "test_experiment_01"
    ofol, mdfol = _seed_notebook_outputs(repo, ename, ["SST", "MLD"])
    make_papermill_notebook(ofol / "MLD_rendered.ipynb", error=(1, "ValueError", "boom"))

    uploader = pushit.FigshareUploader(figshare_token, ename, str(mdfol))
    article_id = uploader._get_or_create_article()
    fake_figshare.seed_file(article_id, "SST_rendered.ipynb", (ofol / "SST_rendered.ipynb").read_bytes())
    fake_figshare.seed_file(article_id, "SST_01.png", (mdfol / "SST_01.png").read_bytes())

    _run_pushit(["--check-figshare-integrity"])  # must not raise/exit

    out = capsys.readouterr().out
    assert "safe to publish" in out.lower()
    assert "MLD" not in out
