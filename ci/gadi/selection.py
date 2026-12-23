"""Check the effective notebook array and separate restored files from reruns."""
import json
from pathlib import Path
import re
import sys


def selection(requested, explicit):
    names = requested.read_text().splitlines()
    if not names or len(set(names)) != len(names) or any(
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", n) for n in names
    ):
        raise SystemExit("Expected distinct notebook names in mkfigs.sh")
    if explicit and explicit.split() != names:
        raise SystemExit("mkfigs.sh does not match the requested notebooks")
    return names


def separate(names, output, urls, saved):
    saved.mkdir()
    for name in json.loads(urls.read_text()):
        if name.startswith("_"):
            continue
        if Path(name).name != name:
            raise SystemExit(f"Invalid restored name: {name}")
        rendered = output / f"{name}_rendered.ipynb"
        markdown = output / "mkmd" / f"{name}.md"
        if name in names:
            for path in (rendered, markdown):
                if path.exists():
                    path.rename(saved / path.name)
        elif not markdown.is_file() or not rendered.is_file() or "cells" not in json.loads(rendered.read_text()):
            raise SystemExit(f"Incomplete restore: {name}")


if __name__ == "__main__":
    requested = Path(sys.argv[1])
    names = selection(requested, sys.argv[2])
    if len(sys.argv) > 3:
        separate(names, Path(sys.argv[3]), Path(sys.argv[4]), requested.parent / "previous")
