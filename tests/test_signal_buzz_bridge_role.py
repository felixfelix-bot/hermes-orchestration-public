#!/usr/bin/env python3
"""Contract tests — roles/41-signal-buzz-bridge `nak` dependency (2026-10-13).

The Signal<->Buzz bridge shells out to `nak` (nostr CLI). A freshly re-homed
bridge host (node-f) lacked it and the unit crash-looped
(`FileNotFoundError: .../.local/bin/nak`). The role now installs the pinned
release when absent.

Run: python3 -m pytest tests/test_signal_buzz_bridge_role.py -q
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "41-signal-buzz-bridge"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def test_nak_version_pinned():
    assert DEFAULTS.get("nak_version", "").startswith("v")


def test_nak_install_task_present():
    assert ".local/bin/nak" in TASKS
    assert "fiatjaf/nak/releases/download" in TASKS
    assert "get_url" in TASKS


def test_nak_install_is_idempotent():
    assert "Check for nak" in TASKS
    assert "not (nak_bin.stat.exists" in TASKS
