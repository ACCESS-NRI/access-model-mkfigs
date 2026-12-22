"""Identify the runner's preview inputs and verify the publication copy."""
import hashlib
import json
from pathlib import Path
import sys

METADATA = ("request.json", "run.json", "changes.patch", "requested.txt", "refs", "jobid", "ci.env")


def digest(state, output):
    if output.is_symlink() or not output.is_dir():
        raise ValueError("Expected a real output directory")
    entries = []
    paths = [(name, state / name) for name in METADATA]
    paths.extend(("output/" + path.relative_to(output).as_posix(), path)
                 for path in sorted(output.rglob("*")))
    for name, path in paths:
        if path.is_symlink():
            raise ValueError(f"Unexpected link: {name}")
        if path.is_dir() and name.startswith("output/"):
            continue
        if not path.is_file():
            raise ValueError(f"Expected a regular file: {name}")
        checksum = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        entries.append((name, checksum.hexdigest()))
    return hashlib.sha256(json.dumps(entries).encode()).hexdigest()


if __name__ == "__main__":
    print(digest(Path(sys.argv[1]), Path(sys.argv[2])))
