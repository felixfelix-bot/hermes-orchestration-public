#!/usr/bin/env python3
"""Contract tests for roles/73-hermes-fork-runtime.

Pins the three things the node-f gateway migration had to fix by hand so a future
edit cannot silently let them drift again: the gateway ExecStart re-pin (drop-in
that survives self-update), the launcher repoint, and the idempotent placement
gate apply.

Run: python3 -m pytest tests/test_role73_fork_runtime.py -q
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "73-hermes-fork-runtime"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
DROPIN = ROOT / "systemd" / "hermes-gateway.service.d" / "00-exec-fork-runtime.conf"
PLAYBOOK = (ROOT / "playbook-node.yml").read_text()


def _task(fragment: str) -> dict:
    for task in TASKS:
        if isinstance(task, dict) and fragment.lower() in (task.get("name") or "").lower():
            return task
    raise AssertionError(f"no task matching {fragment!r}")


def test_role_is_gated_and_enabled_by_default():
    assert DEFAULTS.get("hermes_fork_runtime_enabled") is True
    end = _task("skip nodes excluded")
    assert "hermes_fork_runtime_enabled" in end["when"]


def test_execstart_dropin_pins_the_fork_runtime():
    assert DROPIN.is_file(), "the ExecStart re-pin drop-in must ship in the repo"
    text = DROPIN.read_text()
    # systemd requires an empty ExecStart= before overriding the base unit.
    assert "ExecStart=" in text
    assert "hermes-agent/venv/bin/hermes gateway run" in text


def test_role_installs_the_execstart_dropin():
    task = _task("pin the gateway execstart")
    copy = task.get("copy") or task.get("ansible.builtin.copy")
    assert "00-exec-fork-runtime.conf" in str(copy["src"])
    assert "00-exec-fork-runtime.conf" in str(copy["dest"])


def test_role_repoints_the_launcher():
    task = _task("repoint")
    assert "hermes_fork_launcher" in str(task)


def test_role_applies_the_placement_patch_idempotently():
    task = _task("apply the max-headroom placement gate")
    cmd = str(task.get("command") or task.get("ansible.builtin.command"))
    assert "placement_gate_patch.py" in cmd
    # idempotent: only a real "applied" is a change
    assert task.get("changed_when") == "'applied' == (hfr_patch.stdout | trim)"
    assert task.get("failed_when") is False


def test_playbook_runs_the_role():
    assert "73-hermes-fork-runtime" in PLAYBOOK


def test_readme_documents_gating():
    readme = (ROLE / "README.md").read_text()
    assert "hermes_fork_runtime_enabled" in readme
    assert "placement_gate_patch.py" in readme
