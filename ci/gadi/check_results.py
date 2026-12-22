"""Require execution and preview evidence for every selected notebook."""
from pathlib import Path
import re
import sys


def check(requested, output, preview):
    names = requested.read_text().split()
    if not names or len(names) != len(set(names)):
        raise SystemExit("Expected a non-empty list of distinct notebooks")
    directory = output / "mkmd"
    statuses = directory / "status"
    # Older single-job runners only report per-notebook outcomes in the log.
    log = "" if statuses.is_dir() else (directory / "mkfigs_run.log").read_text()
    accepted = set(re.findall(r"^ +OK +(?:\(\d+ PNGs?\) +)?(\S+) *$", preview.read_text(), re.M))
    for name in names:
        if statuses.is_dir():
            status = statuses / f"{name}.txt"
            ok = status.is_file() and status.read_text().strip() == "OK"
        else:
            outcomes = re.findall(rf"\b(OK|FAILED) +{re.escape(name)} *$", log, re.M)
            ok = outcomes == ["OK"]
        if not ok or name not in accepted or not (output / f"{name}_rendered.ipynb").is_file():
            raise SystemExit(f"Missing or unsuccessful notebook result: {name}")


if __name__ == "__main__":
    check(*map(Path, sys.argv[1:]))
