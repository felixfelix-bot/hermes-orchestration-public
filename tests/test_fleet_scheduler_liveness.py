#!/usr/bin/env python3
"""Tests for fleet_scheduler_liveness (P3, 2026-10-09).

The crash-loop that this guards (NameError in fleet_scheduler) kept is-active
"active" between restarts, so only the RESTART COUNTER reveals it.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, HERE.parent / "scripts" / "fleet" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fsl = _load("fleet_scheduler_liveness")


def test_ok_when_active_and_stable():
    assert fsl.assess("active", 5, 5)[0] == "ok"


def test_ok_first_sample_even_high_counter():
    # A node that just deployed and restarted has a high counter but is healthy.
    assert fsl.assess("active", 3121, None)[0] == "ok"


def test_critical_when_inactive():
    status, msg = fsl.assess("failed", 0, 0)
    assert status == "critical" and "failed" in msg


def test_critical_when_restarts_grow():
    status, msg = fsl.assess("active", 6, 5)
    assert status == "critical" and "crash-looping" in msg


def test_unknown_unit_is_critical():
    assert fsl.assess("unknown", 0, None)[0] == "critical"
