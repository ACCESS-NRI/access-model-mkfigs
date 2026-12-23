# Copyright 2024 ACCESS-NRI and contributors. See the top-level COPYRIGHT file for details.
# SPDX-License-Identifier: Apache-2.0

"""Extra notebook parameters: MKFIGS_PARAMETERS in mkfigs.sh -> papermill -> landing page.

mkfigs.sh can set, for example,

    export MKFIGS_PARAMETERS="NYEARS=2 averaging_period=[1908,1909]"

and mkfigs.run passes these to papermill for every notebook, on top of the four
parameters it always passes (esm_file, papermill, cwd, nbname). Each value is read
as YAML, so 2 is an int, [1908,1909] a list and abc a string; a date such as
1908-01-01 stays a string, as papermill itself would read it. Papermill only
replaces variables a notebook sets in its cell tagged "parameters"; a notebook that
doesn't set one ignores it (papermill warns).

Papermill records the parameters in each rendered notebook's metadata, which is
where pushit reads them back for the landing page.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import yaml

#: Parameters mkfigs.run always passes itself; MKFIGS_PARAMETERS may not set them.
RESERVED = ("esm_file", "papermill", "cwd", "nbname")


class _NoDatesSafeLoader(yaml.SafeLoader):
    """SafeLoader that leaves dates and timestamps (start_date=1908-01-01) as strings.

    Plain SafeLoader turns them into datetime.date/datetime objects, which json.dumps
    (format_parameters) can't serialise. Papermill reads its -y parameters the same way.
    """


_NoDatesSafeLoader.yaml_implicit_resolvers = {
    first: [r for r in resolvers if r[0] != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def parse_parameters(text: str) -> dict:
    """Parse 'NAME=VALUE NAME=VALUE ...' (MKFIGS_PARAMETERS) into a dict, YAML-reading each VALUE.

    Raises ValueError on an entry without '=', a NAME that isn't a Python identifier,
    a reserved NAME, an empty or unreadable VALUE, or a NAME given twice.
    """
    params: dict = {}
    for item in shlex.split(text or ""):
        name, sep, value = item.partition("=")
        if not sep or not name.isidentifier():
            raise ValueError(f"MKFIGS_PARAMETERS: expected NAME=VALUE, got {item!r}")
        if name in RESERVED:
            raise ValueError(f"MKFIGS_PARAMETERS: {name} is set by mkfigs itself and can't be overridden")
        if name in params:
            raise ValueError(f"MKFIGS_PARAMETERS: {name} is given more than once")
        if not value:
            raise ValueError(f"MKFIGS_PARAMETERS: {name} has no value")
        try:
            params[name] = yaml.load(value, Loader=_NoDatesSafeLoader)
        except yaml.YAMLError as exc:
            raise ValueError(f"MKFIGS_PARAMETERS: can't read the value of {name} ({value!r}): {exc}") from None
    return params


def format_parameters(params: dict) -> str:
    """'NYEARS=2 averaging_period=[1908,1909]' ('' for none): compact, so parse_parameters reads it back."""
    return " ".join(f"{k}={json.dumps(v, separators=(',', ':'))}" for k, v in params.items())


def read_run_parameters(rendered: Path) -> dict:
    """The extra parameters a rendered notebook ran with ({} if none, or if it can't be read).

    Reads papermill's record in the notebook metadata and leaves out mkfigs' own four.
    """
    try:
        meta = json.loads(Path(rendered).read_text()).get("metadata", {})
        params = meta.get("papermill", {}).get("parameters", {}) or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return {k: v for k, v in params.items() if k not in RESERVED}
