#!/usr/bin/env python3
"""Tests for scripts/fleet/dispatch_health_check.py (B)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import dispatch_health_check as d  # noqa: E402

CFG = "kanban:\n  dispatch_in_gateway: true\n  dispatch_interval_seconds: 120\n"


def test_yaml_scalar():
    assert d._yaml_scalar(CFG, "dispatch_in_gateway") == "true"
    assert d._yaml_scalar(CFG, "dispatch_interval_seconds") == "120"
    assert d._yaml_scalar(CFG, "missing") is None


def test_status_disabled():
    r = d.evaluate({"dispatch_in_gateway": False}, {}, {}, [])
    assert r["status"] == "disabled"


def test_status_frozen():
    r = d.evaluate({"dispatch_in_gateway": True}, {}, {}, ["/tmp/ESTOP"])
    assert r["status"] == "frozen"


def test_status_parked_when_saturated():
    counts = {"b": {"ready": 69, "running": 2}}
    head = {"target_workers": 2, "can_dispatch": True}
    r = d.evaluate({"dispatch_in_gateway": True}, counts, head, [])
    assert r["status"] == "parked" and r["ready"] == 69


def test_status_ok_when_slot_free():
    counts = {"b": {"ready": 5, "running": 0}}
    head = {"target_workers": 2, "can_dispatch": True}
    r = d.evaluate({"dispatch_in_gateway": True}, counts, head, [])
    assert r["status"] == "ok"


def test_status_blocked_when_cannot_dispatch():
    counts = {"b": {"ready": 5, "running": 0}}
    head = {"target_workers": 2, "can_dispatch": False}
    r = d.evaluate({"dispatch_in_gateway": True}, counts, head, [])
    assert r["status"] == "blocked"
