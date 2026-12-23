"""Exercise the shipped workflow with local inputs only."""
import os
from pathlib import Path
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/mkfigs.yml").read_text())
GADI = ROOT / "ci/gadi/mkfigs_ci.sh"


def step(job, name):
    return next(s["run"] for s in WORKFLOW["jobs"][job]["steps"] if s.get("name") == name)


def shell(script, **values):
    return subprocess.run(["bash", "-ec", script], text=True, capture_output=True,
                          env={**os.environ, **values})


def test_shell_syntax():
    for job in WORKFLOW["jobs"].values():
        for item in job["steps"]:
            if "run" in item:
                subprocess.run(["bash", "-n", "-c", item["run"]], check=True)


@pytest.mark.parametrize("changes", [
    {"NOTEBOOKS": "   "}, {"ENAMES": "A\nB"}, {"NB_DIR": "/tmp"},
    {"NB_DIR": "a/../b"}, {"ENAMES": "A..B"}, {"GITHUB_REF": "refs/tags/test"},
    {"GITHUB_EVENT_NAME": "pull_request"}, {"ENAMES": "A="}, {"NOTEBOOKS": "*"}, {"NOTEBOOKS": "SST SST"},
    {},
])
def test_plan(tmp_path, changes):
    env = dict(MODE_LABEL="preview a branch", GITHUB_REF="refs/heads/test",
               GITHUB_EVENT_NAME="workflow_dispatch", ENAMES="A B", NOTEBOOKS="SST",
               NB_DIR="notebooks/polished-python", ESM_FILE="", PARAMETERS="NYEARS=5",
               MKFIGS_VERSION="pinned", MKFIGS_REPO="example/repo", GITHUB_REF_NAME="test",
               GITHUB_OUTPUT=str(tmp_path / "outputs"))
    result = shell(step("plan", "Check inputs and list the experiments"), **{**env, **changes})
    assert (result.returncode != 0) == bool(changes), result.stderr
    if not changes:
        assert '"ename":"B"' in (tmp_path / "outputs").read_text()


def test_exact_tag_filter():
    script = GADI.read_text().split("latest_render() {", 1)[1].split("remote_snapshot()", 1)[0]
    result = shell("latest_render() {" + script + """
latest_render <<'TAGS'
a refs/tags/A+B-2026.01.001
b refs/tags/A+B-test-2026.11.000
c refs/tags/A+B-2026.02.000
d refs/tags/A+B-2026.02.000-extra
TAGS
""", ENAME="A+B")
    assert result.stdout.strip() == "A+B-2026.02.000 c"


@pytest.mark.parametrize("code", ["1", "137", "", "0"])
def test_wait_requires_success(code):
    script = step("run", "Wait for the PBS jobs").replace("source gadi.sh", """
gadi() { echo "job=123 state=F exit=$CODE"; }
sleep() { exit 2; }
""")
    assert shell(script, CODE=code).returncode == (0 if code == "0" else 1)


@pytest.mark.parametrize("status, preview, success", [
    ("OK", "OK", True), ("FAILED", "OK", False), ("", "OK", False),
    ("OK", "PREV COMMITTED", False), ("legacy", "OK", True),
])
def test_notebook_gate(tmp_path, status, preview, success):
    import sys
    md = tmp_path / "mkmd"
    md.mkdir()
    (tmp_path / "requested").write_text("SST\n")
    (tmp_path / "SST_rendered.ipynb").touch()
    (tmp_path / "preview").write_text(f"  {preview}     SST\n")
    if status == "legacy":
        (md / "mkfigs_run.log").write_text("time INFO OK     SST\n")
    else:
        (md / "status").mkdir()
        if status:
            (md / "status/SST.txt").write_text(status)
    proc = subprocess.run([sys.executable, GADI.with_name("check_results.py"),
                           "requested", ".", "preview"], cwd=tmp_path)
    assert (proc.returncode == 0) == success


def test_run_isolation_and_recovery(tmp_path):
    script = """
cd "$RUNNER_TEMP"
ssh() {
    shift
    case $1 in
        mkdir|test) "$@" ;;
        *) return 1 ;;
    esac
}
rsync() {
    if [[ $1 == fake:* ]]; then cp "${1#fake:}" "$2"
    elif [[ $1 == ci.env ]]; then cp ci.env "${2#fake:}"
    else cp request.json "${5#fake:}"; fi
}
""" + step("run", "Send settings and script to Gadi")
    env = dict(RUNNER_TEMP=str(tmp_path), WORK=str(tmp_path), GITHUB_REPOSITORY="owner/paper",
               GITHUB_RUN_ID="10", GITHUB_RUN_ATTEMPT="1", RESUME_RUN="", GITHUB_REF_NAME="main",
               GITHUB_ENV=str(tmp_path / "env"), GITHUB_OUTPUT=str(tmp_path / "outputs"),
               MODE="new", ENAME="A.ci", GADI="fake", PICK_UP="false", GITHUB_SHA="a" * 40,
               ESM_FILE="/scratch/aa/a.json", NOTEBOOKS="SST", NB_DIR="notebooks", GADI_PROJECT="aa",
               RUN_URL="original", GITHUB_ACTOR="user", GITHUB_ACTOR_ID="1", MKFIGS_SHA="",
               PARAMETERS="NYEARS=5", MKFIGS_VERSION="pinned", WORKFLOW_SHA="b" * 40)
    result = shell(script, **env)
    assert result.returncode == 0, result.stderr
    assert shell(script, **env).returncode != 0
    state = tmp_path / "owner/paper/new/A.ci/10-1/checkout.ci"
    env.update(GITHUB_RUN_ATTEMPT="2")
    assert shell(script, **env).returncode == 0
    assert (state.parents[1] / "10-2/checkout.ci").is_dir()
    env.update(PICK_UP="true", RESUME_RUN="10-1")
    assert shell(script, **env).returncode != 0
    (state / "jobid").write_text("42")
    assert shell(script, **env).returncode == 0
    env.update(PARAMETERS="NYEARS=20")
    assert shell(script, **env).returncode != 0


def test_restored_files_do_not_count_as_fresh(tmp_path):
    import runpy
    separate = runpy.run_path(str(GADI.with_name("selection.py")))["separate"]
    urls = tmp_path / "urls"
    urls.write_text('{"SST":"old","MLD":"old"}')
    (tmp_path / "mkmd").mkdir()
    for nb in ("SST", "MLD"):
        (tmp_path / f"{nb}_rendered.ipynb").write_text('{"cells":[]}')
        (tmp_path / f"mkmd/{nb}.md").touch()
    separate(["SST"], tmp_path, urls, tmp_path / "old")
    assert not (tmp_path / "mkmd/SST.md").exists()
    assert (tmp_path / "old/SST_rendered.ipynb").exists()
    assert (tmp_path / "MLD_rendered.ipynb").exists()
    with pytest.raises(SystemExit, match="Incomplete restore"):
        separate([], tmp_path, urls, tmp_path / "other")


def test_recovery_links_current_artifact_and_original_source():
    script = step("run", "Build the site and the preview page (no Figshare)")
    assert '--run-url "$RUN_URL"' in script
    assert 'Source: $SOURCE_URL' in script and 'SOURCE_SHA:0:7' in script


@pytest.mark.parametrize("line, success", [
    ("module load conda/analysis3-26.08 # pinned", True),
    ("module load missing", False), ("module load x y", False),
])
def test_load_python(tmp_path, line, success):
    (tmp_path / "mkfigs.sh").write_text(f"module purge\nmodule use /test/modules\n{line}\n")
    code = GADI.read_text().split("load_python() {", 1)[1].split("read_token()", 1)[0]
    script = 'module() { echo "$*"; [[ $* != "load missing" ]]; }\nload_python() {' + code + "load_python"
    result = shell(script, CHECKOUT=str(tmp_path), NB_DIR=".", MKFIGS_DIR="mkfigs")
    assert (result.returncode == 0) == success
    assert result.stdout.startswith("purge\nuse /test/modules\n")


def test_snapshot_binds_preview_inputs(tmp_path):
    import runpy
    import shutil
    module = runpy.run_path(str(GADI.with_name("snapshot.py")))
    digest = module["digest"]
    for name in module["METADATA"]:
        (tmp_path / name).write_text(name)
    output = tmp_path / "output"
    output.mkdir()
    (output / "SST.png").write_bytes(b"first")
    approved = digest(tmp_path, output)
    copy = tmp_path / "copy"
    shutil.copytree(output, copy)
    assert digest(tmp_path, copy) == approved
    (output / "SST.png").write_bytes(b"other")
    assert digest(tmp_path, output) != approved
    (tmp_path / "changes.patch").write_text("different source")
    assert digest(tmp_path, copy) != approved
    uploaded = digest(tmp_path, copy, publication=True)
    (copy / "mkfigs.sh").write_text("changed")
    assert digest(tmp_path, copy, publication=True) != uploaded
    (copy / "link").symlink_to(output)
    with pytest.raises(ValueError, match="Unexpected link"):
        digest(tmp_path, copy)


@pytest.mark.parametrize("failure", ["commit", "tag", "bundle", "publish"])
def test_publication_retry(tmp_path, failure):
    # No real Git identity, Figshare client, credentials or network calls.
    body = GADI.read_text().split('    plan="$STATE/plan.json"', 1)[1].split('    echo "bundle written', 1)[0]
    script = r"""
set -euo pipefail
cd "$STATE"
plan="$STATE/plan.json"
CHECKOUT=$STATE
approved=example
publication_digest() { echo digest; }
FIGSHARE_TOKEN=dummy
ENAME=A
BASE=base
ACTOR=test
ACTOR_ID=1
MKFIGS_DIR=external
RUN_URL=example
python3() {
    case "$*" in
        *--publish*)
            echo publish >> calls
            [[ $FAIL != publish ]] || return 1
            echo '{}' > "$plan.tmp" ;;
        *--ename*) echo upload >> calls ;;
        *) return 1 ;;
    esac
}
git() {
    case " $* " in
        *" commit "*) [[ $FAIL != commit ]] || return 1; touch committed ;;
        *" tag -a "*) [[ $FAIL != tag ]] || return 1; touch tagged ;;
        *" bundle "*) [[ $FAIL != bundle ]] || return 1; touch bundled ;;
        *" show-ref "*) test -f tagged ;;
        *" symbolic-ref "*) echo refs/heads/eval-A ;;
        *" HEAD^ "*) echo base ;;
        *" rev-parse "*) if [[ -f committed ]]; then echo tip; else echo base; fi ;;
    esac
}
""" + body.split("    if [[ ! -f $STATE/uploaded", 1)[0] + """
field() {
    case $1 in
        branch) echo eval-A ;;
        tag) echo A-2026.12.000 ;;
        *) echo example ;;
    esac
}
    if [[ ! -f $STATE/uploaded""" + body.split("    if [[ ! -f $STATE/uploaded", 1)[1]
    first = shell(script, STATE=str(tmp_path), FAIL=failure)
    assert first.returncode != 0
    retry = shell(script, STATE=str(tmp_path), FAIL="")
    assert (retry.returncode == 0) == (failure != "publish"), retry.stderr
    assert (tmp_path / "bundled").exists() == (failure != "publish")
    assert (tmp_path / "calls").read_text().splitlines() == ["upload", "publish"]


def test_resume_refuses_changed_publication_copy(tmp_path):
    script = GADI.read_text().split('CHECKOUT=$(cat "$STATE/publication-path")', 1)[1].split(
        '\n    fi\n    cd "$CHECKOUT/$NB_DIR"', 1)[0]
    (tmp_path / "uploaded").write_text("approved")
    (tmp_path / "uploaded-tree").write_text("original")
    result = shell("approved=approved\npublication_digest() { echo changed; }\n" + script, STATE=str(tmp_path))
    assert result.returncode != 0 and "checkout changed" in result.stderr


@pytest.mark.parametrize("prerelease, expected", [("true", False), ("false", True)])
def test_latest_release(tmp_path, prerelease, expected):
    # Intercept the API and ls-remote before running the shipped planning step.
    script = """
curl() {
    [[ ${!#} == https://api.example/repos/example/repo/releases/latest ]] || return 1
    printf '{"tag_name":"v1.2.3","draft":false,"prerelease":%s}' "$PRERELEASE"
}
git() {
    if [[ $1 == check-ref-format ]]; then command git "$@"; return; fi
    [[ $1 == ls-remote && $3 == refs/tags/v1.2.3 ]] || return 1
    printf '%s\\trefs/tags/v1.2.3^{}\\n' "$COMMIT"
    printf '%s\\trefs/tags/v1.2.3\\n' "$OBJECT"
}
""" + step("plan", "Check inputs and list the experiments")
    result = shell(script, MODE_LABEL="preview a branch", GITHUB_REF="refs/heads/test",
                   GITHUB_EVENT_NAME="workflow_dispatch", ENAMES="A", NOTEBOOKS="SST",
                   NB_DIR="notebooks", ESM_FILE="", PARAMETERS="", MKFIGS_VERSION="latest release",
                   MKFIGS_REPO="example/repo", GITHUB_API_URL="https://api.example",
                   GITHUB_REF_NAME="test", GITHUB_OUTPUT=str(tmp_path / "outputs"),
                   PRERELEASE=prerelease, COMMIT="a" * 40, OBJECT="b" * 40)
    assert (result.returncode == 0) == expected, result.stderr
    if expected:
        assert "mkfigs_sha=" + "a" * 40 in (tmp_path / "outputs").read_text()
