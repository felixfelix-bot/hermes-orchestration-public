#!/usr/bin/env python3
"""Tests for the peer-health staleness guard (§14.21).

A lagging/dead peer must never be used for routing or rebalance decisions, so
`fleet_queue.load_peers()` drops any peer whose `ts` is older than
`PEER_MAX_AGE_S`, and both the scheduler tick and `fleet_queue sweep` build
their peer set through it. Run:
  /usr/bin/python3 -m pytest scripts/fleet/test_fleet_peer_freshness.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fq = _load("fleet_queue")


def _peer(node, headroom, age_s, now):
    return {"node": node, "ts": now - age_s, "headroom_score": headroom,
            "fit": {"node": node, "repos": [], "capabilities": [],
                    "exclusions": [], "max_class": "heavy"}}


def _write_peers(tmp, peers):
    d = tmp / "bot" / "peers"
    d.mkdir(parents=True, exist_ok=True)
    for p in peers:
        (d / f"{p['node']}.health.json").write_text(json.dumps(p))


_ME = {"node": "node-a", "headroom_score": 0.0}
_FIT = {"node": "node-a", "repos": [], "capabilities": [], "exclusions": [],
        "max_class": "heavy"}
_TASK = {"resource_class": "medium", "requires": [], "exclusions": [],
         "repo": "", "created_ts": 0.0}


def test_load_peers_drops_stale(tmp_path, monkeypatch):
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")
    now = 1000.0
    _write_peers(tmp_path, [_peer("node-b", 0.9, 10, now),
                            _peer("dead", 0.9, 9999, now)])
    assert {p["node"] for p in fq.load_peers(now)} == {"node-b"}


def test_load_peers_prefers_health_over_heartbeat(tmp_path, monkeypatch):
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")
    now = 1000.0
    d = tmp_path / "bot" / "peers"
    d.mkdir(parents=True)
    (d / "node-b.json").write_text(json.dumps({"node": "node-b", "ts": now - 5}))
    (d / "node-b.health.json").write_text(json.dumps(_peer("node-b", 0.7, 5, now)))
    got = fq.load_peers(now)
    assert len(got) == 1 and got[0]["headroom_score"] == 0.7


def test_load_peers_keeps_newest_on_tie(tmp_path, monkeypatch):
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")
    now = 1000.0
    d = tmp_path / "bot" / "peers"
    d.mkdir(parents=True)
    (d / "node-b.health.json").write_text(json.dumps(_peer("node-b", 0.2, 50, now)))
    (d / "node-b.health2.json").write_text(json.dumps(_peer("node-b", 0.8, 5, now)))
    got = fq.load_peers(now)
    assert len(got) == 1 and got[0]["headroom_score"] == 0.8


def test_should_yield_ignores_stale_peer(tmp_path, monkeypatch):
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")
    now = 1000.0
    _write_peers(tmp_path, [_peer("node-b", 0.9, 9999, now)])
    stale = fq.load_peers(now)
    assert fq.should_yield(_TASK, _ME, stale, _FIT, now) is None
    assert fq.route(_TASK, _ME, stale, _FIT, now)[0] != "defer"


def test_route_still_defers_to_fresh_peer(tmp_path, monkeypatch):
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")
    now = 1000.0
    _write_peers(tmp_path, [_peer("node-b", 0.9, 5, now)])
    fresh = fq.load_peers(now)
    assert fq.should_yield(_TASK, _ME, fresh, _FIT, now) == "node-b"
