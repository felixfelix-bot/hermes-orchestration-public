#!/usr/bin/env python3
"""Contract tests — role 73 gateway ExecStart must avoid the managed-runtime stub.

node-f (2026-10-13): the fork-runtime drop-in's ExecStart ran the venv console
script / bundled stub, which re-execs through the managed tools runtime
(tools/python-3.14.7) that lacks the agent deps ("No module named 'yaml'"), so
the unit crash-looped (NRestarts > 120) and the gateway never served the goals.
Fix: run the venv interpreter on the CLI module directly.

Run: python3 -m pytest tests/test_fork_runtime_execstart.py -q
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DROPIN = (ROOT / "systemd" / "hermes-gateway.service.d" / "00-exec-fork-runtime.conf").read_text()
DEFAULTS = (ROOT / "roles" / "73-hermes-fork-runtime" / "defaults" / "main.yml").read_text()
TASKS = (ROOT / "roles" / "73-hermes-fork-runtime" / "tasks" / "main.yml").read_text()


def _exec_lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip().startswith("ExecStart=") and ln.strip() != "ExecStart="]


def test_execstart_runs_venv_interpreter_on_module():
    execs = _exec_lines(DROPIN)
    assert execs, "no non-empty ExecStart line"
    line = execs[-1]
    assert "venv/bin/python -m hermes_cli.main gateway run" in line
    # must not point at the re-exec'ing stub / console script
    assert not line.endswith("venv/bin/hermes gateway run")
    assert ".hermes/bin/hermes" not in line


def test_default_exec_matches():
    assert "-m hermes_cli.main gateway run" in DEFAULTS


def test_reload_is_unconditional_and_restart_gated():
    # reload must not be conditional on the drop-in changing (self-update rewrites
    # the base unit without a reload)
    assert "- name: Reload user systemd (gateway exec drop-in)" in TASKS
    assert "gateway_enabled | default(true) | bool" in TASKS
