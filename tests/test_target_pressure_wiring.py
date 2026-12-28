#!/usr/bin/env python3
"""§32.4 wiring: target-pressure multiplier applied to the price chain.

Run:
  /usr/bin/python3 -m pytest tests/test_target_pressure_wiring.py -q
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

import flat_router  # noqa: E402
import quota_clock  # noqa: E402


class _CK:
    def __init__(self, v):
        self.v = v

    def predict(self):
        return self.v


def test_compute_effective_price_applies_pace():
    base = flat_router.compute_effective_price("deepinfra", 1.0)
    up = flat_router.compute_effective_price("deepinfra", 1.0, pace_mult=2.0)
    down = flat_router.compute_effective_price("deepinfra", 1.0, pace_mult=0.5)
    assert up > base > down, (base, up, down)


def test_compute_effective_price_bad_pace_is_neutral():
    base = flat_router.compute_effective_price("deepinfra", 1.0)
    for bad in (0.0, None, float("inf"), float("nan")):
        assert flat_router.compute_effective_price("deepinfra", 1.0, pace_mult=bad) == base, bad


def test_target_pace_mult_over_target_raises(monkeypatch):
    now = time.time()
    monkeypatch.setattr(quota_clock, "next_reset", lambda provider, kind="session": now + 3600)
    prov = {"consumption_kalman": _CK(400.0), "quota_total": 1000.0, "quota_remaining": 200.0}
    # used=800, burn=400 over 1h, elasticity 1.0 → m = 2.0
    m = flat_router._target_pace_mult("ollama_cloud_2", prov)
    assert abs(m - 2.0) < 0.05, m


def test_target_pace_mult_no_data_is_neutral(monkeypatch):
    now = time.time()
    monkeypatch.setattr(quota_clock, "next_reset", lambda provider, kind="session": now + 3600)
    assert flat_router._target_pace_mult("p", {}) == 1.0
    assert flat_router._target_pace_mult("p", {"quota_total": 0}) == 1.0
    assert flat_router._target_pace_mult(
        "p", {"consumption_kalman": _CK(0.0), "quota_total": 100, "quota_remaining": 1}) == 1.0


def test_target_pace_mult_disabled_kill_switch(monkeypatch):
    now = time.time()
    monkeypatch.setattr(quota_clock, "next_reset", lambda provider, kind="session": now + 3600)
    monkeypatch.setattr(flat_router, "_TARGET_PRESSURE_ENABLED", False)
    prov = {"consumption_kalman": _CK(400.0), "quota_total": 1000.0, "quota_remaining": 200.0}
    assert flat_router._target_pace_mult("p", prov) == 1.0


def test_target_pace_mult_neutral_without_anchor(monkeypatch):
    monkeypatch.setattr(quota_clock, "next_reset", lambda provider, kind="session": None)
    prov = {"consumption_kalman": _CK(400.0), "quota_total": 1000.0, "quota_remaining": 200.0}
    assert flat_router._target_pace_mult("p", prov) == 1.0
