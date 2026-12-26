#!/usr/bin/env python3
"""Tests for the fleet heartbeat transport ordering (Phase V3.2).

LAN > FIPS > NetBird > other, stable within a class, last-working first inside
its own class. Pure functions from scripts/fleet/fleet_heartbeat.py.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "fh", ROOT / "scripts" / "fleet" / "fleet_heartbeat.py")
fh = importlib.util.module_from_spec(spec)
sys.modules["fh"] = fh
spec.loader.exec_module(fh)


def test_classify_transports():
    assert fh._classify("192.0.2.2.32") == "lan"
    assert fh._classify("node-a.local") == "lan"
    assert fh._classify("fd00:1234::1") == "fips"
    assert fh._classify("198.51.100.22.201") == "netbird"
    assert fh._classify("203.0.113.128.219") == "other"


def test_order_prefers_lan_then_fips_then_netbird():
    hosts = ["198.51.100.22.201", "fd00:1234::1", "192.0.2.2.32", "203.0.113.128.219"]
    assert fh._order_hosts(hosts) == [
        "192.0.2.2.32", "fd00:1234::1", "198.51.100.22.201", "203.0.113.128.219"]


def test_last_working_first_within_its_class():
    hosts = ["192.0.2.2.23", "192.0.2.2.32", "198.51.100.22.201"]
    assert fh._order_hosts(hosts, last="192.0.2.2.32") == [
        "192.0.2.2.32", "192.0.2.2.23", "198.51.100.22.201"]


def test_order_is_stable_without_last():
    hosts = ["fd00::2", "fd00::1"]
    assert fh._order_hosts(hosts) == ["fd00::2", "fd00::1"]


def test_node_pubkey_prefers_sibling_npub(monkeypatch, tmp_path):
    import json
    keydir = tmp_path / "keys"
    keydir.mkdir()
    (keydir / "n.nsec").write_text("ab" * 32 + "\n")
    hexpub = "3a" * 32
    (keydir / "n.npub").write_text(hexpub + "\n")
    monkeypatch.setattr(fh, "BOT", tmp_path)
    (tmp_path / "hermes_ops.json").write_text(json.dumps({"node_nsec": str(keydir / "n.nsec")}))
    assert fh.node_pubkey() == hexpub
    assert fh.hermes_node_id() == __import__("hashlib").sha256(bytes.fromhex(hexpub)).hexdigest()[:32]
