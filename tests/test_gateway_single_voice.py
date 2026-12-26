#!/usr/bin/env python3
"""Contract tests — per-node gateway/voice gate (D-129 one voice, 2026-10-13).

Only one node should run the Hermes gateway + operator responders (node-f). A
proxy/leader node (node-a) is set `gateway_enabled=false` so it serves the
shared LLM proxy with no second gateway or responder.

Run: python3 -m pytest tests/test_gateway_single_voice.py -q
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "00-bootstrap"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
INVENTORY = (ROOT / "inventory.ini").read_text()


def test_gateway_enabled_defaults_true():
    assert DEFAULTS.get("gateway_enabled") is True


def test_enable_is_gated():
    assert "gateway_enabled | bool" in TASKS


def test_nongateway_stands_down_voices():
    assert "not (gateway_enabled | bool)" in TASKS
    for unit in ("hermes-gateway.service", "buzz-responder.service", "decisions-responder.service"):
        assert unit in TASKS


def _host_line(prefix: str) -> str:
    for line in INVENTORY.splitlines():
        if line.startswith(prefix + " "):
            return line
    raise AssertionError(f"{prefix} inventory line not found")


def test_node-a_is_not_a_gateway():
    line = _host_line("node-a")
    assert "gateway_enabled=false" in line


def test_node-f_is_a_gateway():
    line = _host_line("node-f")
    assert "gateway_enabled=false" not in line
