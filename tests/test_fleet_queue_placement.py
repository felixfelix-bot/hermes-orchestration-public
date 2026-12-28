#!/usr/bin/env python3
"""Placement wiring tests for fleet_queue (max-headroom rule, 2026-10-12).

Verifies the gateway host defers batch work to any fitting peer, that a
gateway host still falls back to a local claim when the fleet is otherwise
unavailable (no deadlock), and that `headroom()` prefers the Kalman forecast.

Run:
  python3 -m pytest tests/test_fleet_queue_placement.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))

import fleet_queue as fq  # noqa: E402

FIT = {"repos": ["market"], "capabilities": [], "exclusions": [],
       "max_class": "heavy"}


def _task(**kw):
    d = {"resource_class": "medium", "requires": [], "exclusions": [],
         "repo": "", "created_ts": 0.0}
    d.update(kw)
    return d


def _peer(name, headroom, fit=FIT):
    return {"node": name, "headroom_score": headroom, "fit": fit}


def _write_policy(tmp_path, **over):
    pol = {"gateway_hosts": ["node-a"],
           "scopes": ["kanban_worker", "ansible_deploy", "build"],
           "horizon_s": 60}
    pol.update(over)
    p = tmp_path / "placement_policy.json"
    p.write_text(json.dumps(pol))
    return p


def test_gateway_host_defers_to_fitting_peer(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(_write_policy(tmp_path)))
    me = {"node": "node-a", "headroom_score": 0.9}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"]),
                        me, [_peer("node-f", 0.5)], FIT, now=100)
    assert dec == "defer", why
    assert "gateway-host" in why


def test_gateway_host_degrades_when_no_fitting_peer(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(_write_policy(tmp_path)))
    me = {"node": "node-a", "headroom_score": 0.9}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"]),
                        me, [], FIT, now=100)
    assert dec == "claim", why  # safe fallback: work is never lost


def test_gateway_host_defers_only_until_fallback(tmp_path, monkeypatch):
    # Anti-deadlock (review B2): after FALLBACK_S (1800) the gateway host may
    # claim even though a fitting peer exists.
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(_write_policy(tmp_path)))
    me = {"node": "node-a", "headroom_score": 0.9}
    t = _task(resource_class="heavy", requires=["repo:market"], created_ts=0)
    dec, _ = fq.route(t, me, [_peer("node-f", 0.5)], FIT, now=100)
    assert dec == "defer"
    dec2, why2 = fq.route(t, me, [_peer("node-f", 0.5)], FIT, now=2000)
    assert dec2 == "claim", why2


def test_non_gateway_host_unaffected_by_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(_write_policy(tmp_path)))
    me = {"node": "node-f", "headroom_score": 0.9}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"]),
                        me, [_peer("node-e", 0.2)], FIT, now=100)
    assert dec == "claim", why


def test_headroom_prefers_kalman_forecast():
    # instantaneous 0.20 but the trajectory is rising -> forecast wins
    h = {"headroom_score": 0.20, "headroom_pred_60s": 0.80}
    assert fq.headroom(h) == 0.80


def test_headroom_falls_back_to_score_without_forecast():
    assert fq.headroom({"headroom_score": 0.2}) == 0.2


def test_route_without_policy_unchanged(tmp_path, monkeypatch):
    # No policy file -> permissive defaults -> a busy gateway host still claims
    # (backward compatible with the pre-policy behaviour).
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(tmp_path / "missing.json"))
    me = {"node": "node-a", "headroom_score": 0.9}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"]),
                        me, [_peer("node-f", 0.2)], FIT, now=100)
    assert dec == "claim", why
