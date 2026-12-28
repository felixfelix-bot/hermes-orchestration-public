#!/usr/bin/env python3
"""Tests for scripts/fleet/bandwidth_digest.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import bandwidth_digest as bd  # noqa: E402


def test_merge_reports_sums_and_sorts():
    a = {"total_bytes": 30, "rows": [
        {"scope": "iface", "name": "wlp58s0", "rx": 10, "tx": 5},
        {"scope": "service", "name": "operator@example.com", "rx": 3, "tx": 2},
    ]}
    b = {"total_bytes": 5, "rows": [
        {"scope": "iface", "name": "wlp2s0", "rx": 4, "tx": 1},
        {"scope": "iface", "name": "wlp58s0", "rx": 1, "tx": 1},
    ]}
    m = bd.merge_reports([a, b])
    by = {(r["scope"], r["name"]): r for r in m["rows"]}
    assert by[("iface", "wlp58s0")]["rx"] == 11
    assert by[("iface", "wlp58s0")]["tx"] == 6
    assert m["rows"][0]["name"] == "wlp58s0"  # largest first
    assert m["total_bytes"] == 27


def test_format_digest_contains_total_and_level():
    merged = {"total_bytes": 100 * 1024 ** 3, "rows": [
        {"scope": "iface", "name": "wlp58s0", "rx": 1, "tx": 1}]}
    text = bd.format_digest(merged, 350, "warn")
    assert "100.0GB" in text and "350" in text and "[warn]" in text
    assert "wlp58s0" in text


def test_remote_report_none_on_failure():
    # A bogus ssh target must not raise.
    assert bd.remote_report("no-such-host-xyz", 1) is None
