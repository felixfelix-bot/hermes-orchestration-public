#!/usr/bin/env python3
"""ADR-019: compression cost/quality objective + judge."""
from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "scripts" / "engine" / "src"
sys.path.insert(0, str(SRC))

import compression_objective as co  # noqa: E402


def test_cost_plain():
    # 1M tokens at $1/M = $1
    assert abs(co.cost_usd(1_000_000, 1.0) - 1.0) < 1e-9


def test_cost_cache_reduces_and_prefill_raises():
    plain = co.cost_usd(1_000_000, 1.0)
    cached = co.cost_usd(1_000_000, 1.0, cache_hit_tokens=1_000_000, cache_rate_frac=0.1)
    assert cached < plain
    pref = co.cost_usd(1_000_000, 1.0, cache_hit_tokens=1_000_000,
                       cache_rate_frac=0.1, re_prefill_tokens=1_000_000)
    assert pref > cached


def test_quality_loss_blend():
    assert co.quality_loss(1.0) == 0.0
    assert co.quality_loss(0.0) == 0.7
    assert co.quality_loss(1.0, retry_rate=1.0, loop_rate=0.0) == 0.15


def test_objective_quality_first():
    cheap_bad = {"threshold": 0.3, "cost": 0.01, "quality": 0.4}
    dear_good = {"threshold": 0.6, "cost": 0.05, "quality": 0.98}
    # lam=1.0 (quality-first) → prefer the higher-quality option
    best = co.best_threshold([cheap_bad, dear_good], lam=1.0)
    assert best["threshold"] == 0.6
    # lam=0.0 (cost-only) → prefer the cheaper option
    best0 = co.best_threshold([cheap_bad, dear_good], lam=0.0)
    assert best0["threshold"] == 0.3


def test_best_threshold_empty():
    assert co.best_threshold([]) is None


def test_judge_score_fail_open():
    # unreachable endpoint → None (never raises)
    assert co.judge_score("q", "a", base_url="http://127.0.0.1:1") is None
