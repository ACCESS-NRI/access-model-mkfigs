# Copyright 2024 ACCESS-NRI and contributors. See the top-level COPYRIGHT file for details.
# SPDX-License-Identifier: Apache-2.0

"""
mkfigs-run – run evaluation notebooks via papermill.

Called by mkfigs.sh after modules are loaded.  Receives ENAME, ESMDIR, and
WFOLDER as command-line arguments. Optional extra notebook parameters come from
the MKFIGS_PARAMETERS variable (see _parameters.py).

Usage (via mkfigs.sh):
    qsub mkfigs.sh

After the job completes, run `python3 -m mkfigs.pushit` on a login node (from
the directory containing mkfigs.sh) to upload figures to Figshare and prepare
the git commit. The exact commands are printed at the end of the job.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

from . import get_mkfigs_version
from ._parameters import format_parameters, parse_parameters
from ._paths import SUBMISSION_LOCK
from ._sources import check_unique_stems, is_external, notebook_path, notebook_stem, write_source


def _extract_notebook_error(rendered_path: Path) -> str | None:
    """Return the last error cell output from a rendered notebook, ANSI-stripped."""
    try:
        with open(rendered_path) as f:
            nb = json.load(f)
        for cell in reversed(nb.get("cells", [])):
            for output in cell.get("outputs", []):
                if output.get("output_type") == "error":
                    ename = output.get("ename", "")
                    evalue = output.get("evalue", "")
                    tb = "\n".join(output.get("traceback", []))
                    tb = re.sub(r'\x1b\[[0-9;]*m', '', tb)
                    return f"{ename}: {evalue}\n{tb}"
    except Exception:
        pass
    return None


def _fix_kernel(nb_path: Path) -> Path:
    """Normalise the notebook kernel to 'python3' so papermill can execute it.

    Notebooks opened interactively in ARE may have a kernel name like
    'conda-env-analysis3-25.07-py' that does not exist on the command line.
    This writes the kernel-fixed notebook to a private, PID-suffixed copy
    next to nb_path and returns that path — nb_path itself is never
    modified. Concurrent mkfigs-run jobs (e.g. multiple experiments queued
    at once, all reading the same shared notebooks/<name>.ipynb template)
    used to race on an in-place tmp.replace(nb_path) of that shared file;
    writing a private copy per run removes the shared mutable state.
    """
    with open(nb_path) as f:
        d = json.load(f)
    d["metadata"]["kernelspec"]["display_name"] = "Python 3 (ipykernel)"
    d["metadata"]["kernelspec"]["name"] = "python3"
    fixed = nb_path.with_name(f"{nb_path.stem}.kernel-fixed.{os.getpid()}.ipynb")
    with open(fixed, "w") as f:
        json.dump(d, f)
    return fixed


def _check_nci_environment() -> None:
    try:
        import nci_ipynb  # noqa: F401
    except ModuleNotFoundError:
        sys.exit(
            "ERROR: nci_ipynb not found.\n"
            "Please load the conda environment before running this script:\n\n"
            "  module purge\n"
            "  module use /g/data/xp65/public/modules\n"
            "  module load conda/analysis3\n"
        )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--ename",   required=True, help="Experiment name (ENAME)")
    p.add_argument("--esmdir",  required=True, help="Path to ESM datastore JSON")
    p.add_argument("--wfolder", required=True, help="Repo root folder")
    p.add_argument(
        "--notebooks-subdir", default="",
        help="Subdirectory under <wfolder>/notebooks/ where the .ipynb files "
             "actually live (e.g. 'polished-python' for access-cm3-paper-1). "
             "Default '' preserves the original access-om3-paper-1 layout, "
             "where notebooks sit directly in <wfolder>/notebooks/.",
    )
    return p.parse_args()


def setup_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)s %(levelname)-8s %(message)s"
    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(str(log_file)),
        ],
    )
    return logging.getLogger(__name__)


def run_notebook(
    nb: str, esmdir: str, ofol: Path, notebooks_dir: Path, repo_root: Path | None = None,
    parameters: dict | None = None,
) -> bool:
    """Strip outputs, run via papermill, convert to markdown. Returns True on success.

    *nb* is an mkfigs.sh entry: a notebook name in *notebooks_dir*, or a path from
    *repo_root* such as external/access-om3-paper-1/notebooks/SST (see _sources.py).
    The notebook runs from its own directory (so it can import the helpers next to
    it) and its outputs are named after its stem. *parameters* (from
    MKFIGS_PARAMETERS) are passed to papermill after mkfigs' own four.
    """
    nb_path = notebook_path(nb, notebooks_dir, repo_root or notebooks_dir.parent)
    nb = notebook_stem(nb)
    fixed_path = _fix_kernel(nb_path)

    try:
        rendered = str(ofol / f"{nb}_rendered.ipynb")
        result = subprocess.run(
            [
                "papermill", str(fixed_path), rendered,
                "-p", "esm_file", esmdir,
                "-p", "papermill", "True",
                "-p", "cwd", str(ofol) + "/",
                "-p", "nbname", f"{nb}.ipynb",
                # YAML keeps each value's type (an int stays an int, a list a list)
                *(["-y", yaml.safe_dump(parameters)] if parameters else []),
            ],
            cwd=str(nb_path.parent),
        )
    finally:
        fixed_path.unlink(missing_ok=True)

    subprocess.run(
        ["jupyter", "nbconvert", "--to", "markdown", rendered],
        check=False,
    )
    return result.returncode == 0


def main() -> None:
    _check_nci_environment()
    args = parse_args()

    ename  = args.ename
    esmdir = args.esmdir
    # Notebooks name their figure paths after the experiment (MkmdWriter); make
    # that the ENAME mkfigs-pushit will upload under, whatever the datastore path looks like.
    os.environ["MKFIGS_ENAME"] = ename
    notebooks_dir = Path(args.wfolder) / "notebooks" / args.notebooks_subdir

    ofol  = notebooks_dir / f"mkfigs_output_{ename}"
    mdfol = ofol / "mkmd"
    mdfol.mkdir(parents=True, exist_ok=True)

    log = setup_logging(mdfol / "mkfigs_run.log")

    mkfigs_ver = get_mkfigs_version()

    log.info("Experiment            : %s", ename)
    log.info("ESMDIR                : %s", esmdir)
    log.info("Output dir            : %s", ofol)
    log.info("Log file              : %s", mdfol / "mkfigs_run.log")
    log.info("access-model-mkfigs   : %s", mkfigs_ver)
    try:
        parameters = parse_parameters(os.environ.get("MKFIGS_PARAMETERS", ""))
    except ValueError as exc:
        log.error("%s", exc)
        sys.exit(1)
    log.info("Notebook parameters   : %s", format_parameters(parameters) or "(none: notebook defaults)")

    notebooks_env = os.environ.get("MKFIGS_NOTEBOOKS", "")
    if not notebooks_env:
        log.error("MKFIGS_NOTEBOOKS env var not set — run via mkfigs.sh")
        sys.exit(1)
    entries = [n for n in notebooks_env.split(":") if n]
    try:
        check_unique_stems(entries)
    except ValueError as exc:
        log.error("%s", exc)
        sys.exit(1)
    repo_root = Path(args.wfolder)
    # Outputs, status files and the report all use the notebook's stem.
    notebooks = [notebook_stem(e) for e in entries]

    # mkfigs.submit runs each notebook in its own job (MKFIGS_SKIP_REPORT=1) and then a
    # summary job (MKFIGS_REPORT_ONLY=1) that reports on all of them, using the status
    # files each job leaves in mkmd/status/.
    if os.environ.get("MKFIGS_REPORT_ONLY") != "1":
        log.info("")
        log.info("Running %d notebooks ...", len(notebooks))
        log.info("")
        for entry, nb in zip(entries, notebooks):
            log.info("START  %s", entry)
            if is_external(entry):  # record where it came from, for the landing page
                write_source(mdfol, entry, notebook_path(entry, notebooks_dir, repo_root))
            else:
                (mdfol / "sources" / f"{nb}.json").unlink(missing_ok=True)
            # (only passed when set, so the call is unchanged for runs without them)
            ok = run_notebook(entry, esmdir, ofol, notebooks_dir, repo_root,
                              **({"parameters": parameters} if parameters else {}))
            _write_status(mdfol, nb, ok)
            if ok:
                log.info("OK     %s", nb)
            else:
                log.error("FAILED %s", nb)

    if os.environ.get("MKFIGS_SKIP_REPORT") == "1":
        return
    _report(notebooks, ofol, mdfol, log)
    _print_next_steps(Path(args.wfolder), notebooks_dir)
    if os.environ.get("MKFIGS_REPORT_ONLY") == "1" and os.environ.get("MKFIGS_RELEASE_SUBMISSION_LOCK") == "1":
        (ofol / SUBMISSION_LOCK).rmdir()


def _write_status(mdfol: Path, nb: str, ok: bool) -> None:
    """Record one notebook's result as mkmd/status/<nb>.txt ("OK" or "FAILED")."""
    status_dir = mdfol / "status"
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / f"{nb}.txt").write_text("OK\n" if ok else "FAILED\n")


def _read_status(mdfol: Path, nb: str) -> str:
    """Return "OK", "FAILED", or "NOT RUN" (no status file, e.g. its job was killed)."""
    try:
        return (mdfol / "status" / f"{nb}.txt").read_text().strip() or "NOT RUN"
    except FileNotFoundError:
        return "NOT RUN"


def _report(notebooks: list[str], ofol: Path, mdfol: Path, log: logging.Logger) -> None:
    """Log which notebooks succeeded or failed and write mkfigs_errors.log for the failures."""
    status = {nb: _read_status(mdfol, nb) for nb in notebooks}
    succeeded = [nb for nb in notebooks if status[nb] == "OK"]
    failed    = [nb for nb in notebooks if status[nb] != "OK"]

    log.info("")
    log.info("=" * 56)
    log.info("Run complete")
    log.info("=" * 56)
    log.info("Output folder : %s", ofol)
    log.info("Markdown dir  : %s", mdfol)
    log.info("Log file      : %s", mdfol / "mkfigs_run.log")

    if succeeded:
        log.info("Succeeded (%d): %s", len(succeeded), ", ".join(succeeded))
    if failed:
        log.error("FAILED    (%d): %s", len(failed), ", ".join(failed))
        errors_log = mdfol / "mkfigs_errors.log"
        with open(errors_log, "w") as ef:
            for nb in failed:
                rendered = ofol / f"{nb}_rendered.ipynb"
                ef.write(f"{'=' * 56}\n")
                ef.write(f"FAILED: {nb}\n")
                ef.write(f"{'=' * 56}\n")
                if status[nb] == "NOT RUN":
                    ef.write("(no result recorded: the notebook's job did not finish, e.g. walltime or memory)\n\n")
                    continue
                error = _extract_notebook_error(rendered)
                ef.write(error + "\n" if error else "(no error output found in rendered notebook)\n")
                ef.write("\n")
        log.error("Error details: %s", errors_log)

def _print_next_steps(wfolder: Path, notebooks_dir: Path) -> None:
    """Print the login-node commands to run after the batch job."""
    wfolder, notebooks_dir = wfolder.resolve(), notebooks_dir.resolve()
    mkfigs_src = wfolder / "external" / "access-model-mkfigs" / "src"
    sep = "=" * 56
    lines = [
        "", sep, "Run complete — next steps on a login node:", sep, "",
        "  module purge",
        "  module use /g/data/xp65/public/modules",
        "  module load conda/analysis3",
    ]
    if mkfigs_src.is_dir():
        lines.append(f'  export PYTHONPATH="{mkfigs_src}:${{PYTHONPATH}}"')
    lines += [
        f"  cd {notebooks_dir}",
        "",
        "  python3 -m mkfigs.pushit --dry-run                   # optional preview",
        "  python3 -m mkfigs.pushit",
        "  python3 -m mkfigs.pushit --check-figshare-integrity  # optional, before publishing",
        "  # log in to Figshare and publish the article, then:",
        "  python3 -m mkfigs.pushit --check-figshare-upload",
        sep, "",
    ]
    print("\n".join(lines))


if __name__ == "__main__":
    main()
