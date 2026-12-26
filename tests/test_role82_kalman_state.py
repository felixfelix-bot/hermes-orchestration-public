#!/usr/bin/env python3
"""WS2A: Kalman state/history replication must be installed and low-priority."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_role82_installs_and_enables_timer():
    text = (ROOT / "roles" / "82-kalman-state" / "tasks" / "main.yml").read_text()
    assert "state_replicate.py" in text
    assert "kalman-state-replicate.timer" in text
    assert "enabled: true" in text
    assert "state: started" in text


def test_replication_unit_is_low_priority():
    text = (ROOT / "systemd" / "kalman-state-replicate.service").read_text()
    assert "Nice=19" in text
    assert "MemoryMax=256M" in text
