#!/usr/bin/env python3
"""Regression guards for the ansible-stall bound (2026-10-09).

An intermittent remote-module stall on the memory/IO-tight manager hung a
converge for 400 s+ with no output. The bound is now: a per-task `task_timeout`
in ansible.cfg, and a wall-clock `timeout` around each ansible run in
scripts/deploy.sh. These tests keep that bound from being weakened.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_ansible_cfg_bounds_each_task():
    cfg = (ROOT / "ansible.cfg").read_text()
    m = re.search(r"^task_timeout\s*=\s*(\d+)\s*$", cfg, re.M)
    assert m, "ansible.cfg must set a positive task_timeout"
    assert int(m.group(1)) > 0


def test_ansible_task_timeout_env_can_override():
    if not shutil.which("ansible-config"):
        pytest.skip("ansible-config not installed")
    r = subprocess.run(
        ["ansible-config", "dump"], cwd=str(ROOT),
        capture_output=True, text=True,
        env={**os.environ, "ANSIBLE_TASK_TIMEOUT": "0"})
    line = next((ln for ln in r.stdout.splitlines() if ln.startswith("TASK_TIMEOUT")), "")
    assert line.rstrip().endswith("= 0"), line


def test_deploy_sh_bounds_each_run():
    s = (ROOT / "scripts" / "deploy.sh").read_text()
    assert 'RUN_TIMEOUT="${DEPLOY_TIMEOUT_S:-1800}"' in s, "default bound must be 1800"
    assert "run_pb()" in s, "deploy.sh must define the bounded run helper"
    assert 'run_pb "$PB_BIN" "${CHECK[@]}"' in s, "the --check run must be bounded"
    assert 'run_pb "$PB_BIN" "${COMMON[@]}"' in s, "the apply run must be bounded"
    assert "is_timeout_rc" in s, "timeout must be distinguished from a plain failure"
    assert "DEPLOY_TIMEOUT_S must be a non-negative integer" in s, \
        "an invalid DEPLOY_TIMEOUT_S must be rejected"
