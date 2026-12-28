#!/usr/bin/env python3
"""WS4: the session hygiene report is installed and scheduled by IaC."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_role23_installs_script_config_and_timer():
    text = (ROOT / "roles" / "23-state-health" / "tasks" / "main.yml").read_text()
    assert "session_hygiene_report.py" in text
    assert "session_hygiene.yaml" in text
    assert "session-hygiene.timer" in text
    assert "session-hygiene.timer" in text


def test_service_is_low_priority():
    unit = (ROOT / "systemd" / "session-hygiene.service").read_text()
    assert "Nice=19" in unit
    assert "MemoryMax=128M" in unit
