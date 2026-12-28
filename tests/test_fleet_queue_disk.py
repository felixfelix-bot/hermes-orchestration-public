#!/usr/bin/env python3
"""Tests for the disk estimate in scripts/fleet/fleet_queue.py (Phase V6.1/V6.3)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "fq", ROOT / "scripts" / "fleet" / "fleet_queue.py")
fq = importlib.util.module_from_spec(spec)
sys.modules["fq"] = fq
spec.loader.exec_module(fq)


def test_explicit_disk_tag_wins():
    r = fq.classify("b", "r", "some task", "", explicit_tags="disk:42")
    assert r["disk_gb_est"] == 42.0
    assert r["disk_heavy"] is True


def test_keyword_estimate_openwrt_is_heavy():
    r = fq.classify("b", "r", "Build the openwrt SDK image", "")
    assert r["disk_gb_est"] >= 15
    assert r["disk_heavy"] is True


def test_default_estimate_by_class():
    light = fq.classify("b", "r", "readme typo", "")
    assert light["resource_class"] == "light" and light["disk_gb_est"] == 1.0
    med = fq.classify("b", "r", "tweak the thing", "")
    assert med["resource_class"] == "medium" and med["disk_gb_est"] == 5.0


def test_disk_fit_gate():
    # node free 43G reserve 40 -> only 3G available: light ok, heavy not
    node = {"disk_free_gb": 43}
    assert fq.disk_fit(node, {"disk_gb_est": 2}, reserve_gb=40) is True
    assert fq.disk_fit(node, {"disk_gb_est": 15}, reserve_gb=40) is False
    # node-e free 128 reserve 10 -> heavy ok
    assert fq.disk_fit({"disk_free_gb": 128}, {"disk_gb_est": 15}, reserve_gb=10) is True


def test_disk_defer_picks_most_free_peer():
    me = {"node": "node-a", "disk_free_gb": 43}
    peers = [{"node": "node-e", "disk_free_gb": 128}, {"node": "node-f", "disk_free_gb": 60}]
    d = fq.disk_defer(me, peers, {"disk_gb_est": 15}, reserve_gb=40)
    assert d == "node-e"
    # when no peer can take it, no defer
    assert fq.disk_defer(me, [{"node": "node-f", "disk_free_gb": 45}],
                         {"disk_gb_est": 15}, reserve_gb=40) is None


def test_claim_warning_only_for_disk_heavy_misfit():
    cob = {"node": "node-a", "disk_free_gb": 43}
    assert fq.disk_claim_warning(cob, {"disk_gb_est": 15}, reserve_gb=40) is not None
    assert fq.disk_claim_warning(cob, {"disk_gb_est": 2}, reserve_gb=40) is None
    assert fq.disk_claim_warning({"node": "node-e", "disk_free_gb": 128},
                                 {"disk_gb_est": 15}, reserve_gb=10) is None

