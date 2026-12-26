#!/usr/bin/env python3
"""Contract tests for roles/76-signal-platform — single-owner gateway Signal (2026-10-13).

The Hermes gateway answers Signal only on the node that owns the signal-cli
daemon. Two nodes sharing one Signal account fight over the single receive
socket (`ReceiveHelper - Connection closed unexpectedly, reconnecting`), which
surfaces to the operator as a flapping / double "voice" (D-129). This role makes
ownership explicit config-as-code: exactly ONE node carries
`fleet_signal_enabled=true` (node-f); every other node keeps the binary but tears
the gateway Signal platform down.

Run: python3 -m pytest tests/test_signal_platform_single_owner.py -q
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "76-signal-platform"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
INVENTORY = (ROOT / "inventory.ini").read_text()
PLAYBOOK = (ROOT / "playbook-node.yml").read_text()


def test_disabled_by_default():
    assert DEFAULTS.get("fleet_signal_enabled") is False


def test_manages_gateway_signal_dropin():
    assert "20-signal.conf" in TASKS
    assert "hermes-gateway.service.d" in TASKS


def test_manages_signal_cli_daemon_both_ways():
    assert "signal-cli.service" in TASKS
    # both an enable/start (owner) and a disable/stop (non-owner) path exist
    assert "enabled: true" in TASKS
    assert "enabled: false" in TASKS
    assert "state: stopped" in TASKS


def test_manages_watchdog_both_ways():
    assert "signal-cli-watchdog.timer" in TASKS
    assert "state: stopped" in TASKS


def test_restarts_gateway_on_change():
    combined = TASKS + (ROLE / "handlers" / "main.yml").read_text()
    assert "hermes-gateway.service" in combined


def test_role_wired_into_node_playbook():
    assert "76-signal-platform" in PLAYBOOK


def test_exactly_one_signal_owner_and_it_is_node-f():
    owners = []
    for line in INVENTORY.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        host = line.split()[0]
        if re.search(r"\bfleet_signal_enabled=true\b", line):
            owners.append(host)
    assert owners == ["node-f"], f"expected node-f as the sole Signal owner, got {owners}"


def test_node-a_is_not_the_signal_owner():
    for line in INVENTORY.splitlines():
        if line.strip().startswith("node-a "):
            assert "fleet_signal_enabled=true" not in line
            return
    raise AssertionError("node-a inventory line not found")
