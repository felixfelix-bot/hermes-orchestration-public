#!/usr/bin/env python3
"""Tests for the hermes-agent gateway placement gate (review B5).

Loads the shipped module from patches/hermes-agent/max-headroom-placement/ with
a temp fleet-ops dir and exercises: fail-open, gateway-host hold on a fresh
peer, staleness handling, and HERMES_HOME independence.

Run: python3 -m pytest tests/test_fleet_placement_gate.py -q
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE_SRC = ROOT / "patches" / "hermes-agent" / "max-headroom-placement" / "gateway__fleet_placement.py"
POLICY_SRC = ROOT / "scripts" / "fleet" / "placement_policy.py"


def _load_gate(tmp_path, monkeypatch, hermes_home=None):
    """Materialize a fleet-ops tree under tmp_path and load the gate module."""
    fleet_bot = tmp_path / "fleet-ops" / "bot"
    fleet_scripts = tmp_path / "fleet-ops" / "scripts"
    fleet_bot.mkdir(parents=True, exist_ok=True)
    fleet_scripts.mkdir(parents=True, exist_ok=True)
    shutil.copy(POLICY_SRC, fleet_scripts / "placement_policy.py")
    monkeypatch.setenv("HERMES_FLEET_BOT", str(fleet_bot))
    if hermes_home is not None:
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    sys.modules.pop("placement_policy", None)
    spec = importlib.util.spec_from_file_location(
        f"gate_under_test_{id(tmp_path)}", GATE_SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m, fleet_bot


def _write(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))


def _policy(fleet_bot, **over):
    pol = {"gateway_hosts": ["node-a"],
           "scopes": ["kanban_worker", "ansible_deploy", "build"],
           "peer_stale_after_s": 300, "horizon_s": 60}
    pol.update(over)
    _write(fleet_bot / "placement_policy.json", pol)


def _health(node, score, ts=None):
    return {"node": node, "ts": time.time() if ts is None else ts,
            "headroom_score": score}


def test_fail_open_when_no_policy(tmp_path, monkeypatch):
    # No policy file -> permissive defaults -> not a gateway host -> allow.
    m, fleet_bot = _load_gate(tmp_path, monkeypatch)
    assert m.select_peer() is None
    assert m.local_dispatch_allowed() is True


def test_gateway_host_holds_for_fresh_peer(tmp_path, monkeypatch):
    m, fleet_bot = _load_gate(tmp_path, monkeypatch)
    _policy(fleet_bot)
    _write(fleet_bot / "fleet_health.json", _health("node-a", 0.0))
    _write(fleet_bot / "peers" / "node-f.health.json", _health("node-f", 0.7))
    assert m.select_peer() == "node-f"
    assert m.local_dispatch_allowed() is False


def test_stale_peer_does_not_hold(tmp_path, monkeypatch):
    m, fleet_bot = _load_gate(tmp_path, monkeypatch)
    _policy(fleet_bot)
    _write(fleet_bot / "fleet_health.json", _health("node-a", 0.0))
    _write(fleet_bot / "peers" / "node-f.health.json",
           _health("node-f", 0.9, ts=time.time() - 5000))  # older than window
    assert m.select_peer() is None          # staleness guard -> ignore
    assert m.local_dispatch_allowed() is True


def test_non_gateway_host_never_holds(tmp_path, monkeypatch):
    m, fleet_bot = _load_gate(tmp_path, monkeypatch)
    _policy(fleet_bot, gateway_hosts=[])    # node-f is not a gateway host
    _write(fleet_bot / "fleet_health.json", _health("node-f", 0.0))
    _write(fleet_bot / "peers" / "node-e.health.json", _health("node-e", 0.9))
    assert m.local_dispatch_allowed() is True


def test_fleet_bot_independent_of_hermes_home(tmp_path, monkeypatch):
    # Even with HERMES_HOME pointing at a profile dir, the gate resolves the
    # fleet ops dir (regression: the gateway repoints HERMES_HOME at runtime).
    m, fleet_bot = _load_gate(tmp_path, monkeypatch,
                              hermes_home=tmp_path / "profiles" / "manager")
    _policy(fleet_bot)
    _write(fleet_bot / "fleet_health.json", _health("node-a", 0.0))
    _write(fleet_bot / "peers" / "node-f.health.json", _health("node-f", 0.7))
    assert m.select_peer() == "node-f"
    assert m.local_dispatch_allowed() is False
