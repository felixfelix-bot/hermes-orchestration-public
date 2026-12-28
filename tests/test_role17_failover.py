#!/usr/bin/env python3
"""WS2B: root role installs the failover policy/module, default off."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_role17_installs_failover_module_and_policy():
    text = (ROOT / "roles" / "17-root-active" / "tasks" / "main.yml").read_text()
    assert "router_failover.py" in text
    assert "state/fleet/router_failover.yaml" in text
    assert "bot/router_failover.yaml" in text


def test_failover_policy_defaults_off():
    text = (ROOT / "state" / "fleet" / "router_failover.yaml").read_text()
    assert "enabled: false" in text
    assert "standby: \"\"" in text
    assert "standby_credentialed: false" in text
