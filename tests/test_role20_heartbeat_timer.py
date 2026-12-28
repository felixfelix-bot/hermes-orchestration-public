#!/usr/bin/env python3
"""WS1: the heartbeat timer must be installed and enabled by IaC."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TASKS = ROOT / "roles" / "20-operator-responder" / "tasks" / "main.yml"


def test_role_installs_and_enables_heartbeat_timer():
    text = TASKS.read_text()
    assert "fleet-heartbeat.service" in text
    assert "fleet-heartbeat.timer" in text
    assert "name: fleet-heartbeat.timer" in text
    assert "enabled: true" in text
    assert "state: started" in text
