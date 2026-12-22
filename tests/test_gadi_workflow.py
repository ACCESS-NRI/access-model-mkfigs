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
    {"GITHUB_EVENT_NAME": "pull_request"}, {"ENAMES": "A="}, {"NOTEBOOKS": "*"},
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
