#!/usr/bin/env python3
"""M1/M2 (2026-10-09) — cost-alert honesty: subscription value is not cash.

A ChatGPT-subscription lane (``openai_codex``) records ``cost_usd`` with
``cost_source='estimated'`` (list-price valuation of a flat subscription).
Counting that as real cash made the paid-bleed monitor latch for ~937h and
produced a bogus "SPEND OUTLIER $2.54/h, 2792.9x normal" while real cash was
~$0. Subscription drain is a QUOTA signal, not a dollar bleed.

Run: python3 -m pytest tests/test_cost_alert_honesty.py -q
"""
from __future__ import annotations

import importlib.util
import sqlite3
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_SRC = HERE.parent / "state" / "manager" / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _SRC / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


pb = _load("paid_bleed_monitor")

POLICY = {
    "paid_bleed": {
        "window_seconds": 3600,
        "excluded_lanes": ["ours", "friend", "opencode_go", "ollama_cloud",
                           "neuralwatt"],
        "baseline": {"window_days": 14, "min_samples": 24,
                     "floor_usd_per_hour": 1.0},
        "thresholds_usd_per_hour": {"watch": 6.0, "high": 12.0, "critical": 25.0},
        "baseline_p95_multiple": {"watch": 1.5, "high": 3.0, "critical": 8.0},
    }
}


def _db():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE api_calls (ts REAL, key_name TEXT,"
              " cost_usd REAL, cost_source TEXT)")
    now = time.time()
    # subscription (estimated) — MUST NOT count as cash
    c.execute("INSERT INTO api_calls VALUES (?,?,?,?)",
              (now - 10, "openai_codex", 71.0, "estimated"))
    # real metered cash — MUST count
    c.execute("INSERT INTO api_calls VALUES (?,?,?,?)",
              (now - 10, "deepseek", 2.5, "cached_rate_derived"))
    # excluded flat/quota lane — MUST NOT count
    c.execute("INSERT INTO api_calls VALUES (?,?,?,?)",
              (now - 10, "ours", 5.0, "measured"))
    c.commit()
    return c


def test_real_spend_window_excludes_estimated_and_flat_lanes():
    w = pb.real_spend_window(_db(), time.time(), POLICY)
    assert abs(w["spend"] - 2.5) < 1e-9, w
    lanes = dict(w["lanes"])
    assert "openai_codex" not in lanes, "estimated subscription counted as cash"
    assert "ours" not in lanes
    assert lanes.get("deepseek") == 2.5


def test_lane_filter_excludes_estimated_structurally():
    where, _ = pb._lane_filter(POLICY)
    assert "cost_source" in where and "estimated" in where


def test_codex_quota_message_fires_only_when_drained():
    assert pb.codex_quota_message(10) is None
    assert pb.codex_quota_message(None) is None
    assert "CODEX QUOTA" in pb.codex_quota_message(85)
    assert "EXHAUSTED" in pb.codex_quota_message(100)


def test_cost_escalation_cash_queries_exclude_estimated():
    """The cron's trailing-24h and hourly (EWMA-driver) queries must stay
    cash-only; this guards against reverting either filter."""
    src = (_SRC / "cost-escalation-check.py").read_text()
    assert src.count("COALESCE(cost_source, '') != 'estimated'") >= 2


def test_ewma_baseline_idle_guard_present():
    """A ~$0 baseline must not render a divide-by-~0 multiple."""
    src = (_SRC / "cost-escalation-check.py").read_text()
    assert "baseline ≈ idle" in src


def test_codex_not_counted_toward_no_bleed():
    """A subscription-only hour is 'no bleed', not an outlier."""
    ev = pb.evaluate(_db(), time.time(), policy=POLICY,
                     state_path="/tmp/opencode-pb-test-state.json")
    assert ev["tier"] == "none", ev
    assert abs(ev["hourly_usd"] - 2.5) < 1e-9
