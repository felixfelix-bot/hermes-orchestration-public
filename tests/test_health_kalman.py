#!/usr/bin/env python3
"""ADR-015/016: per-(endpoint, LLM) HealthKalman + probe-gate integration.

Covers the regression fix: a lane that returns errors must have its routing
price raised (health-derived price) and be routed around once failures are
sustained — while a single transient blip must NOT exclude it.

Run:
  /usr/bin/python3 -m pytest tests/test_health_kalman.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

import health_kalman  # noqa: E402
import flat_router  # noqa: E402


def _hk(tmp_path, **kw):
    return health_kalman.HealthKalman(tmp_path / "health_kalman.json", **kw)


# ── filter dynamics ──────────────────────────────────────────────────────────

def test_single_failure_bumps_but_does_not_exclude(tmp_path):
    hk = _hk(tmp_path)
    hk.observe("p", ok=False)
    x = hk.error_prob("p")
    assert x is not None and 0.15 < x < 0.55, x          # bumped
    assert hk.is_unhealthy("p") is False                  # not excluded
    assert hk.health_multiplier("p") > 1.0                # but priced higher


def test_sustained_failures_exclude(tmp_path):
    hk = _hk(tmp_path)
    for _ in range(3):
        hk.observe("p", ok=False)
    assert hk.is_unhealthy("p") is True
    assert hk.health_multiplier("p") == float("inf")


def test_success_decays(tmp_path):
    hk = _hk(tmp_path)
    hk.observe("p", ok=False)
    hk.observe("p", ok=False)
    x_fail = hk.error_prob("p")
    m_fail = hk.health_multiplier("p")
    hk.observe("p", ok=True)
    hk.observe("p", ok=True)
    x_ok = hk.error_prob("p")
    assert x_ok < x_fail
    assert hk.health_multiplier("p") < m_fail


def test_healthy_lane_multiplier_is_one(tmp_path):
    hk = _hk(tmp_path)
    hk.observe("q", ok=True)
    assert hk.error_prob("q") <= health_kalman.ERR_ONSET
    assert hk.health_multiplier("q") == 1.0


def test_multiplier_is_finite_below_exclude(tmp_path):
    hk = _hk(tmp_path)
    hk.observe("p", ok=False)
    m = hk.health_multiplier("p")
    assert 1.0 < m < float("inf")


# ── probe ingestion ──────────────────────────────────────────────────────────

def test_ingest_probe_dedupes_by_ts(tmp_path):
    hk = _hk(tmp_path)
    snap = {"p": {"ts": 100.0, "ok": False, "model": "m"}}
    assert hk.ingest_probe(snap) == 1
    assert hk.ingest_probe(snap) == 0                     # same tick, no recount
    assert hk.samples("p", "m") == 1
    snap2 = {"p": {"ts": 200.0, "ok": True, "model": "m"}}
    assert hk.ingest_probe(snap2) == 1
    assert hk.samples("p", "m") == 2


def test_ingest_ignores_rows_without_ok(tmp_path):
    hk = _hk(tmp_path)
    assert hk.ingest_probe({"p": {"ts": 1.0, "healthy": True}}) == 0
    assert hk.ingest_probe({"_meta": {"ts": 1.0}, "p": {"ts": 2.0, "ok": True}}) == 1


def test_persistence_roundtrip(tmp_path):
    path = tmp_path / "health_kalman.json"
    hk1 = health_kalman.HealthKalman(path)
    hk1.observe("p", ok=False)
    hk1.observe("p", ok=False)
    x1 = hk1.error_prob("p")
    hk2 = health_kalman.HealthKalman(path)
    assert hk2.error_prob("p") == x1


# ── flat_router integration ──────────────────────────────────────────────────

def _patch_probe(monkeypatch, tmp_path, name, row):
    probe = tmp_path / "provider_probe.json"
    probe.write_text(json.dumps({name: row}))
    monkeypatch.setattr(flat_router, "_PROBE_PATH", probe)
    monkeypatch.setattr(flat_router, "_probe_cache", {"mtime": 0.0, "providers": {}})


def test_gate_single_blip_not_excluded(tmp_path, monkeypatch):
    _patch_probe(monkeypatch, tmp_path, "p",
                 {"ts": time.time(), "ok": False, "failure_streak": 1, "healthy": True})
    monkeypatch.setattr(flat_router, "_health_kalman", lambda: _hk(tmp_path))
    assert flat_router._probe_says_unhealthy("p") is False


def test_gate_sustained_failures_excluded_via_kalman(tmp_path, monkeypatch):
    _patch_probe(monkeypatch, tmp_path, "p",
                 {"ts": time.time(), "ok": False, "failure_streak": 3, "healthy": True})
    hk = _hk(tmp_path)
    for _ in range(3):
        hk.observe("p", ok=False, ts=1.0)
    monkeypatch.setattr(flat_router, "_health_kalman", lambda: hk)
    assert flat_router._probe_says_unhealthy("p") is True


def test_gate_legacy_backstop_without_kalman(tmp_path, monkeypatch):
    monkeypatch.setattr(flat_router, "_health_kalman", lambda: None)
    _patch_probe(monkeypatch, tmp_path, "p",
                 {"ts": time.time(), "ok": False, "failure_streak": 2, "healthy": True})
    assert flat_router._probe_says_unhealthy("p") is True
    _patch_probe(monkeypatch, tmp_path, "p",
                 {"ts": time.time() + 1, "ok": True, "failure_streak": 0, "healthy": True})
    assert flat_router._probe_says_unhealthy("p") is False


def test_flat_router_wires_health_into_price():
    src = (ENGINE / "flat_router.py").read_text()
    assert "health_kalman" in src
    assert "health_pricing_multiplier" in src
