#!/usr/bin/env python3
"""Tests for scripts/fleet/fleet_root.py — deterministic Hermes-root election."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("fleet_root", FLEET / "fleet_root.py")
fr = importlib.util.module_from_spec(spec)
sys.modules["fleet_root"] = fr
spec.loader.exec_module(fr)


def _hb(node, nid, ts=1000):
    return {"node": node, "hermes_node_id": nid, "ts": ts}


def test_elect_picks_smallest_id():
    hbs = {"a": _hb("a", "ff" * 16, 1000), "b": _hb("b", "00" * 16, 1000),
           "c": _hb("c", "aa" * 16, 1000)}
    assert fr.elect(hbs, now=1000, stale=30) == ("00" * 16, "b")


def test_elect_ignores_stale_and_missing_ids():
    hbs = {"a": _hb("a", "00" * 16, ts=1000),           # would win but stale
           "b": _hb("b", "aa" * 16, ts=1030),
           "c": {"node": "c", "ts": 1030}}               # no hermes_node_id
    assert fr.elect(hbs, now=1060, stale=30) == ("aa" * 16, "b")


def test_elect_empty():
    assert fr.elect({}, now=1000) is None


def test_status_is_root_when_my_id_is_min(monkeypatch, tmp_path):
    import json
    (tmp_path / "fleet_heartbeat.json").write_text(json.dumps(_hb("me", "00" * 16, 2000)))
    peers = tmp_path / "peers"
    peers.mkdir()
    (peers / "other.json").write_text(json.dumps(_hb("other", "ff" * 16, 2000)))
    monkeypatch.setattr(fr, "BOT", tmp_path)
    monkeypatch.setattr(fr, "LOCAL_HB", tmp_path / "fleet_heartbeat.json")
    monkeypatch.setattr(fr, "PEERS", peers)
    st = fr.status(now=2000)
    assert st["is_root"] is True and st["root_node"] == "me"


def test_load_heartbeats_skips_health_and_ownership(monkeypatch, tmp_path):
    import json
    (tmp_path / "fleet_heartbeat.json").write_text(json.dumps(_hb("me", "00" * 16, 2000)))
    peers = tmp_path / "peers"
    peers.mkdir()
    (peers / "node-b.json").write_text(json.dumps(_hb("node-b", "aa" * 16, 2000)))
    (peers / "node-b.health.json").write_text(json.dumps({"node": "ghost-health"}))
    (peers / "node-b.ownership.json").write_text(json.dumps({"node": "ghost-own"}))
    monkeypatch.setattr(fr, "LOCAL_HB", tmp_path / "fleet_heartbeat.json")
    monkeypatch.setattr(fr, "PEERS", peers)
    assert set(fr.load_heartbeats()) == {"me", "node-b"}


def test_effective_cap_non_root_unchanged():
    assert fr.effective_cap(False, 5, 3) == 3


def test_effective_cap_root_with_two_peers_targets_zero():
    # fresh_nodes counts self: 3 == self + >=2 fresh peers
    assert fr.effective_cap(True, 3, 3, root_offload_max=0) == 0


def test_effective_cap_root_lone_keeps_one():
    assert fr.effective_cap(True, 1, 3, root_offload_max=0) == 1


def test_effective_cap_root_never_exceeds_static_cap():
    assert fr.effective_cap(True, 1, 0, root_offload_max=0) == 0



def test_default_stale_window_covers_heartbeat_push():
    # A sequential heartbeat push can take ~60s; a 30s window marked every
    # real heartbeat stale (observed 2026-10-20). Keep room for one slow push
    # plus a missed tick.
    assert fr.STALE_S >= 120
