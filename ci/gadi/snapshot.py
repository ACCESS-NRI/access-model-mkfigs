"""Identify the runner's preview inputs and verify the publication copy."""
import hashlib
import json
import os
from pathlib import Path
import sys

METADATA = ("request.json", "run.json", "changes.patch", "requested.txt", "refs", "jobid", "ci.env")


def raise_error(error):
    raise error


def digest(state, output, publication=False):
    if output.is_symlink() or not output.is_dir():
        raise ValueError("Expected a real output directory")
    entries = []
    paths = [(name, state / name) for name in METADATA]
    for root, dirs, files in os.walk(output, onerror=raise_error):
        if publication:
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            files = [f for f in files if f != ".git"]
        for child in files + dirs:
            path = Path(root) / child
            paths.append(("output/" + path.relative_to(output).as_posix(), path))
    for name, path in sorted(paths):
        if publication and path.is_symlink():
            entries.append((name, "link:" + os.readlink(path)))
            continue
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
    print(digest(Path(sys.argv[1]), Path(sys.argv[2]), "--publication" in sys.argv))
