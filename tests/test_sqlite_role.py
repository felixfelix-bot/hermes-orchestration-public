"""Regression tests for role 49-sqlite pysqlite3 build/install task."""
from __future__ import annotations

import pathlib

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
TASKS = ROOT / "roles/49-sqlite/tasks/main.yml"


def test_pysqlite3_install_exports_build_flags_and_uses_venv_python():
    tasks = {
        t.get("name"): t
        for t in yaml.safe_load(TASKS.read_text(encoding="utf-8"))
        if isinstance(t, dict)
    }
    task = tasks["Install pysqlite3 ({{ pysqlite3_version }}) against the built SQLite"]
    command = task["shell"]

    # A folded scalar turns separate assignments into arguments to `set`, so
    # the interpreter never runs pip. Keep this as a block script with explicit
    # exports and invoke pip through the venv python (some venvs have no `pip`
    # console script, only `python -m pip`).
    assert "\n" in command
    assert "export PYSQLITE3_USE_SYSTEM_SQLITE=1" in command
    assert 'export CFLAGS="-I$SRC ' in command
    assert 'export LDFLAGS="-L$SRC"' in command
    assert "{{ hermes_venv_dir }}/bin/python\" -m pip install" in command
    assert not command.lstrip().startswith("set -e SRC=")
