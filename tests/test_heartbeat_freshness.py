#!/usr/bin/env python3
"""Tests for heartbeat freshness stamping (WS1)."""
from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "fleet_heartbeat", ROOT / "scripts" / "fleet" / "fleet_heartbeat.py")
fh = importlib.util.module_from_spec(SPEC)
sys.modules["fleet_heartbeat"] = fh
SPEC.loader.exec_module(fh)


def test_stamp_payload_refreshes_ts_and_iso_without_mutating():
    original = {"node": "node-f", "ts": 1, "iso": "old"}
    out = fh._stamp_payload(original, now=1792520000)
    assert out["ts"] == 1792520000
    assert out["iso"] != "old"
    assert original["ts"] == 1
    assert original["iso"] == "old"


def test_stamp_payload_default_is_now():
    out = fh._stamp_payload({"node": "node-f", "ts": 1})
    assert abs(out["ts"] - int(time.time())) < 5
