"""Extra notebook parameters: MKFIGS_PARAMETERS -> papermill -> landing page."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from mkfigs import run as run_mod
from mkfigs._parameters import format_parameters, parse_parameters, read_run_parameters
from mkfigs.pushit import build_run_summary

RUN = datetime(2026, 12, 3, tzinfo=timezone.utc)


# --- parsing --------------------------------------------------------------------------------

def test_parse_reads_values_as_yaml():
    params = parse_parameters("NYEARS=2 averaging_period=[1908,1909] label='a b' flag=true")
    assert params == {"NYEARS": 2, "averaging_period": [1908, 1909], "label": "a b", "flag": True}


def test_parse_empty_is_no_parameters():
    assert parse_parameters("") == {}
    assert parse_parameters("   ") == {}


@pytest.mark.parametrize("text, message", [
    ("NYEARS", "expected NAME=VALUE"),
    ("2x=1", "expected NAME=VALUE"),
    ("NYEARS=", "has no value"),
    ("esm_file=/x.json", "set by mkfigs itself"),
    ("NYEARS=2 NYEARS=3", "more than once"),
    ("x=[1,", "can't read the value"),
])
def test_parse_rejects_bad_entries(text, message):
    with pytest.raises(ValueError, match=message):
        parse_parameters(text)


@pytest.mark.parametrize("value", [
    "1908-01-01", "1908-1-1", "2001-12-14t21:59:43.10-05:00", "2001-12-14 21:59:43.10",
])
def test_parse_keeps_dates_as_strings(value):
    params = parse_parameters(f"start_date='{value}'" if " " in value else f"start_date={value}")
    assert params == {"start_date": value}
    assert parse_parameters(format_parameters(params)) == params
    # and papermill gets the same string back from the -y YAML mkfigs.run sends it
    assert yaml.safe_load(yaml.safe_dump(params)) == params


@pytest.mark.parametrize("value", [
    "2", "-3", "0x1f", "1_000", "2.5", "1e3", ".inf", "true", "False", "yes", "off", "null", "~",
    "abc", "'a b'", '"x"', "[1908,1909]", "[a,1,2.0,true]", "{a:1,b:[2,3]}", "1908", "19080101",
    "1908-01", "01-01-1908", "1908/01/01", "'1908-01-01'",
])
def test_parse_matches_safe_load_for_everything_but_dates(value):
    """Apart from dates, values read exactly as they did with yaml.safe_load."""
    expected = yaml.safe_load(value)
    got = parse_parameters(f"x={value}")["x"]
    assert got == expected and type(got) is type(expected)


def test_format_round_trips_through_parse():
    params = {"NYEARS": 2, "averaging_period": [1908, 1909]}
    assert format_parameters(params) == "NYEARS=2 averaging_period=[1908,1909]"
    assert parse_parameters(format_parameters(params)) == params


# --- papermill ------------------------------------------------------------------------------

def _write_notebook(path: Path):
    path.write_text(json.dumps({
        "cells": [], "metadata": {"kernelspec": {"display_name": "python3", "name": "python3"}},
        "nbformat": 4, "nbformat_minor": 5,
    }))


def _papermill_args(tmp_path, parameters):
    notebooks_dir = tmp_path / "notebooks"
    ofol = notebooks_dir / "mkfigs_output_exp1"
    ofol.mkdir(parents=True)
    _write_notebook(notebooks_dir / "SST.ipynb")
    with patch.object(run_mod.subprocess, "run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0)
        assert run_mod.run_notebook("SST", "/fake/esm.json", ofol, notebooks_dir, parameters=parameters)
    return mock_run.call_args_list[0].args[0]


def test_run_notebook_passes_parameters_to_papermill_as_yaml(tmp_path):
    args = _papermill_args(tmp_path, {"NYEARS": 2, "averaging_period": [1908, 1909]})
    assert args[0] == "papermill"
    assert args[args.index("-p", 3):][:3] == ["-p", "esm_file", "/fake/esm.json"]  # mkfigs' own first
    assert yaml.safe_load(args[args.index("-y") + 1]) == {"NYEARS": 2, "averaging_period": [1908, 1909]}


def test_run_notebook_without_parameters_passes_no_yaml(tmp_path):
    assert "-y" not in _papermill_args(tmp_path, {})
    assert "-y" not in _papermill_args(tmp_path / "again", None)


def test_main_stops_before_running_anything_on_bad_parameters(tmp_path, monkeypatch):
    monkeypatch.setenv("MKFIGS_PARAMETERS", "esm_file=/other.json")
    monkeypatch.setenv("MKFIGS_NOTEBOOKS", "SST")
    monkeypatch.setattr(run_mod, "_check_nci_environment", lambda: None)
    monkeypatch.setattr("sys.argv", ["mkfigs.run", "--ename", "exp1", "--esmdir", "/fake/esm.json",
                                     "--wfolder", str(tmp_path)])
    (tmp_path / "notebooks").mkdir()
    with patch.object(run_mod, "run_notebook") as mock_nb, pytest.raises(SystemExit):
        run_mod.main()
    mock_nb.assert_not_called()


# --- reading them back ----------------------------------------------------------------------

def test_read_run_parameters_leaves_out_mkfigs_own(tmp_path):
    rendered = tmp_path / "SST_rendered.ipynb"
    rendered.write_text(json.dumps({"cells": [], "metadata": {"papermill": {"parameters": {
        "esm_file": "/x.json", "papermill": True, "cwd": "/o/", "nbname": "SST.ipynb", "NYEARS": 2,
    }}}}))
    assert read_run_parameters(rendered) == {"NYEARS": 2}


def test_read_run_parameters_missing_or_unreadable_is_empty(tmp_path):
    assert read_run_parameters(tmp_path / "nope.ipynb") == {}
    (tmp_path / "bad.ipynb").write_text("not json")
    assert read_run_parameters(tmp_path / "bad.ipynb") == {}


# --- landing page ---------------------------------------------------------------------------

def test_summary_has_no_parameters_column_without_parameters():
    plain, md = build_run_summary("expt", "/esm.json", ["SST"], [], [], [], RUN,
                                  run_parameters={"SST": ""})
    assert "Parameters" not in md
    assert "Parameters" not in plain


def test_summary_shows_parameters_per_notebook():
    plain, md = build_run_summary(
        "expt", "/esm.json", ["SST", "MLD"], ["SSH"], [], ["pPV"], RUN,
        run_parameters={"SST": "NYEARS=2", "pPV": "NYEARS=2", "SSH": "NYEARS=2"},
    )
    assert "| Notebook | " in md and "| Parameters | GitHub Issue(s) | Links |" in md
    sst_row = next(line for line in md.splitlines() if line.startswith("| `SST` |"))
    mld_row = next(line for line in md.splitlines() if line.startswith("| `MLD` |"))
    ssh_row = next(line for line in md.splitlines() if line.startswith("| `SSH` |"))
    assert "`NYEARS=2`" in sst_row
    assert "NYEARS" not in mld_row   # ran with its defaults
    assert "NYEARS" not in ssh_row   # failed: no figures to describe
    assert "`MKFIGS_PARAMETERS` in `mkfigs.sh`" in md
    assert "  Parameters      : NYEARS=2 (SST, pPV)" in plain
