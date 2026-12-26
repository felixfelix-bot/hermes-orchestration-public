#!/usr/bin/env python3
"""Tests for benchmark-derived capability candidates (WS3)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "engine" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import capability_candidates as cc  # noqa: E402


BENCH = {"models": {
    "deepseek-flash": {"context_window": 1_048_576, "coding_class": "pro",
                       "tool_use": "strong", "reasoning": "deep"},
    "glm-5.2": {"context_window": 1_048_576, "coding_class": "solid",
                "tool_use": "good", "reasoning": "solid"},
    "glm-4.6v": {"context_window": 262_144, "coding_class": "solid",
                 "tool_use": "good", "vision": "strong",
                 "spatial": "basic", "chart": "strong"},
    "small-256k": {"context_window": 262_144, "coding_class": "solid",
                   "tool_use": "good"},
    "retired-model": {"context_window": 1_048_576, "coding_class": "pro",
                      "tool_use": "strong", "retired": True},
}}


def test_context_levels():
    assert cc.context_level(1_048_576) == "huge"
    assert cc.context_level(262_144) == "large"
    assert cc.context_level(131_072) == "small"


def test_coding_candidates_exclude_retired_and_small_context():
    got = cc.models_from_benchmarks(BENCH, "coding",
                                    projected_context_tokens=300_000)
    assert "deepseek-flash" in got and "glm-5.2" in got
    assert "small-256k" not in got
    assert "retired-model" not in got


def test_code_review_requires_pro_and_deep_reasoning():
    got = cc.models_from_benchmarks(BENCH, "code_review")
    assert got == ["deepseek-flash"]


def test_plotting_requires_chart_spatial_vision():
    got = cc.models_from_benchmarks(BENCH, "plotting")
    assert got == ["glm-4.6v"]


def test_high_priority_prefers_pro_when_available():
    got = cc.models_from_benchmarks(BENCH, "coding", priority="urgent")
    assert got and got[0] == "deepseek-flash"
    got_num = cc.models_from_benchmarks(BENCH, "coding", priority="8")
    assert got_num and got_num[0] == "deepseek-flash"


def test_empty_or_invalid_benchmark_returns_empty():
    assert cc.models_from_benchmarks({}, "coding") == []
    assert cc.models_from_benchmarks({"models": []}, "coding") == []


TIERS = {"tiers": {
    "tier/worker-heavy": {"candidates": ["glm-5.3", "kimi-k3"],
                          "fallback_model": "deepseek-flash"},
    "tier/coding-worker": {"candidates": ["deepseek-flash", "glm-5.3"]},
    "tier/vision-plot": {"candidates": ["gpt-6-astra", "glm-4.6v"]},
}}


def test_models_from_tiers_returns_candidates_and_fallback():
    got = cc.models_from_tiers(TIERS, "code_review")
    assert got == ["glm-5.3", "kimi-k3", "deepseek-flash"]


def test_models_for_task_falls_back_when_benchmark_floor_is_empty():
    got = cc.models_for_task(BENCH, TIERS, "code_review")
    assert "glm-5.3" in got and "deepseek-flash" in got


def test_models_for_task_keeps_benchmark_order_then_tiers():
    got = cc.models_for_task(BENCH, TIERS, "coding", limit=8)
    assert got[0] in ("deepseek-flash", "glm-5.2")
    assert "glm-5.3" in got


def test_quality_floor_prefers_pro_models():
    got = cc.models_from_benchmarks(
        BENCH, "coding", quality_floor={"coding": "pro", "tool_use": "strong"})
    assert got == ["deepseek-flash"]


def test_quality_floor_falls_back_when_it_would_empty_pool():
    only_solid = {"models": {
        "glm-5.2": {"context_window": 1_048_576, "coding_class": "solid",
                    "tool_use": "good"}}}
    got = cc.models_from_benchmarks(
        only_solid, "coding", quality_floor={"coding": "pro"})
    assert got == ["glm-5.2"]


def test_models_for_task_accepts_quality_floor():
    got = cc.models_for_task(
        BENCH, TIERS, "coding", quality_floor={"coding": "pro"})
    assert got and got[0] == "deepseek-flash"
