#!/usr/bin/env python3
"""Unit tests for scripts/fleet/fleet_usage.py (D-128 §2.7.1)."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "fleet"))
import fleet_usage as fu  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _rows():
    # nodeA burns 300k tokens / 5-min bucket; nodeB 600k -> A pressure < B
    return [
        {"ts": 0, "node": "A", "keys": {"ours": {"tokens": 300000}}},
        {"ts": 300, "node": "A", "keys": {"ours": {"tokens": 300000}}},
        {"ts": 0, "node": "B", "keys": {"ours": {"tokens": 600000}}},
        {"ts": 300, "node": "B", "keys": {"ours": {"tokens": 600000}}},
    ]


def test_bucket():
    b = fu._bucket(_rows(), 300)
    check("bucket_aours", b[("A", "ours")] == [300000.0, 300000.0])
    check("bucket_bours", b[("B", "ours")] == [600000.0, 600000.0])


def test_kalman_deterministic_and_ordered():
    p1 = fu.kalman_pressure(_rows(), ref_tph=3_600_000 * 2)
    p2 = fu.kalman_pressure(_rows(), ref_tph=3_600_000 * 2)
    check("deterministic_same_input", p1 == p2)
    check("both_nodes_present", set(p1) == {"A:ours", "B:ours"})
    check("higher_burn_higher_pressure", p1["B:ours"]["pressure"] > p1["A:ours"]["pressure"])
    check("rate_tph_reflects_bucket", abs(p1["A:ours"]["rate_tph"] - 3_600_000) < 1)


def test_empty():
    check("empty_pressure", fu.kalman_pressure([]) == {})


def test_load_series_merge_dedupes_sort():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / "usage_series-A.jsonl").write_text(
            json.dumps({"ts": 20, "node": "A", "keys": {}}) + "\n"
            + json.dumps({"ts": 10, "node": "A", "keys": {}}) + "\n")
        (d / "usage_series-B.jsonl").write_text(
            json.dumps({"ts": 15, "node": "B", "keys": {}}) + "\n")
        rows = fu.load_series([d / "usage_series-A.jsonl", d / "usage_series-B.jsonl"])
        check("merged_sorted", [r["ts"] for r in rows] == [10, 15, 20])


if __name__ == "__main__":
    test_bucket()
    test_kalman_deterministic_and_ordered()
    test_empty()
    test_load_series_merge_dedupes_sort()
    print(f"\n{PASS} checks passed")
