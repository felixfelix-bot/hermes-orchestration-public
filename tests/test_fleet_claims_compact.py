#!/usr/bin/env python3
"""Tests for scripts/fleet/fleet_claims_compact.py (Phase W2.7)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "fcc", ROOT / "scripts" / "fleet" / "fleet_claims_compact.py")
fcc = importlib.util.module_from_spec(spec)
sys.modules["fcc"] = fcc
spec.loader.exec_module(fcc)


def test_dedupes_and_drops_stale_and_caps_keep():
    now = 1_000_000.0
    claims = {
        "b:t1": [{"node": "a", "ts": now}, {"node": "a", "ts": now},   # dup
                 {"node": "b", "ts": now - 10 * 86400}],               # stale (ttl 7d)
        "b:t2": [{"node": n, "ts": now - i} for i, n in enumerate(["a", "b", "c", "d", "e", "f"])],
    }
    out, stats = fcc.compact(claims, now=now, ttl_days=7, keep=5)
    assert out["b:t1"] == [{"node": "a", "ts": now}]
    assert len(out["b:t2"]) == 5                      # keep newest 5
    assert out["b:t2"][-1]["ts"] == now               # newest retained
    assert stats["events_before"] == 9 and stats["events_after"] == 6


def test_compact_state_writes_backup(tmp_path):
    p = tmp_path / "state.json"
    p.write_text('{"tasks":{},"claims":{"x":[{"node":"a","ts":1},{"node":"a","ts":1}]}}')
    rep = fcc.compact_state(p, ttl_days=100000, keep=5)
    assert rep["removed"] == 1
    assert p.with_suffix(".json.bak").exists()
