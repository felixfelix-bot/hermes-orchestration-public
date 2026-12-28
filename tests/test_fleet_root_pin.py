#!/usr/bin/env python3
"""Tests for the FIPS-root leader pin (2026-10-12).

The single-active shared proxy must serve from the node that holds the LLM
credential + recorded data (`node-a`), not whichever node wins the
lexicographic min-node-id election. `fleet_root.elect()` therefore honours an
optional pin (env `FLEET_ROOT_PIN` or `state/fleet/router.json` `active`).

Run: python3 -m pytest tests/test_fleet_root_pin.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import fleet_root as fr  # noqa: E402


def _hb(node: str, nid: str, ts: int) -> dict:
    return {"node": node, "hermes_node_id": nid, "ts": ts}


def _heartbeats(now: int) -> dict:
    # node-a's id is NOT the min; without a pin the election would pick node-f.
    return {
        "node-a": _hb("node-a", "ffffffffffffffffffffffffffffffff", now),
        "node-f": _hb("node-f", "00000000000000000000000000000000", now),
        "node-e": _hb("node-e", "11111111111111111111111111111111", now),
    }


def test_unpinned_election_picks_min_id():
    now = 10_000
    assert fr.elect(_heartbeats(now), now=now) == (
        "00000000000000000000000000000000", "node-f")


def test_pin_forces_the_leader():
    now = 10_000
    got = fr.elect(_heartbeats(now), now=now, pin="node-a")
    assert got == ("ffffffffffffffffffffffffffffffff", "node-a")


def test_pin_is_authoritative_over_a_stale_heartbeat():
    # A stale pinned node still wins (a follower must follow the pin, not elect
    # itself); it must never fall through to another node.
    now = 10_000
    hbs = _heartbeats(now)
    hbs["node-a"]["ts"] = now - 10_000        # stale
    got = fr.elect(hbs, now=now, pin="node-a")
    assert got == ("ffffffffffffffffffffffffffffffff", "node-a")


def test_pin_absent_returns_none_not_another_node():
    # If the pinned node has no heartbeat at all, a follower must NOT self-elect.
    now = 10_000
    got = fr.elect(_heartbeats(now), now=now, pin="does-not-exist")
    assert got is None


def test_follower_does_not_self_elect_when_leader_heartbeat_is_stale(monkeypatch):
    # 2026-10-12: node-f self-elected as root while node-a's heartbeat was stale,
    # started its own proxy + share, and fought the forward. A follower must
    # follow the pin even when the leader's heartbeat is stale.
    monkeypatch.setenv("FLEET_ROOT_PIN", "node-a")
    now = 10_000
    hbs = _heartbeats(now)
    hbs["node-a"]["ts"] = now - 10_000
    monkeypatch.setattr(fr, "load_heartbeats", lambda: hbs)
    monkeypatch.setattr(fr, "_read_json", lambda p, d: {
        "node": "node-f", "hermes_node_id": "00000000000000000000000000000000"})
    st = fr.status(now=now)
    assert st["is_root"] is False
    assert st["root_node"] == "node-a"


def test_load_pin_prefers_env(tmp_path, monkeypatch):
    monkeypatch.setenv("FLEET_ROOT_PIN", "node-a")
    assert fr.load_pin(tmp_path / "router.json") == "node-a"


def test_load_pin_reads_router_active(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_ROOT_PIN", raising=False)
    p = tmp_path / "router.json"
    p.write_text(json.dumps({"active": "node-a", "port": 9099}))
    assert fr.load_pin(p) == "node-a"


def test_load_pin_absent_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("FLEET_ROOT_PIN", raising=False)
    p = tmp_path / "router.json"
    p.write_text(json.dumps({"active": None}))
    assert fr.load_pin(p) is None
    assert fr.load_pin(tmp_path / "nope.json") is None


def test_status_honours_env_pin(monkeypatch):
    # End-to-end: with the pin set, status reports node-a as root.
    now = 10_000
    monkeypatch.setenv("FLEET_ROOT_PIN", "node-a")
    hbs = _heartbeats(now)
    monkeypatch.setattr(fr, "load_heartbeats", lambda: hbs)
    monkeypatch.setattr(fr, "_read_json", lambda p, d: {
        "node": "node-a", "hermes_node_id": "ffffffffffffffffffffffffffffffff"})
    st = fr.status(now=now)
    assert st["root_node"] == "node-a"
    assert st["is_root"] is True


def test_pinned_node_serves_even_when_absent_from_heartbeats(monkeypatch):
    # 2026-10-12: node-a demoted itself to a follower of node-e because its own
    # heartbeat was stale and the pin was treated as a soft preference. The pin
    # must be authoritative for the pinned node itself.
    monkeypatch.setenv("FLEET_ROOT_PIN", "node-a")
    monkeypatch.setattr(fr, "load_heartbeats", lambda: {})     # nothing fresh
    monkeypatch.setattr(fr, "_read_json", lambda p, d: {
        "node": "node-a", "hermes_node_id": "ffffffffffffffffffffffffffffffff"})
    st = fr.status(now=10_000)
    assert st["is_root"] is True
    assert st["root_node"] == "node-a"
    assert st.get("pinned") is True
