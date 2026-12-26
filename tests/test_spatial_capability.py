#!/usr/bin/env python3
"""Tests for scripts/fleet/spatial_capability.py — the production-side spatial
capability floor (shadow-first)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import spatial_capability as sc  # noqa: E402

POLICY = {
    "mode": "shadow",
    "kill_switch_file": ".disable_spatial_routing",
    "scoped_boards": ["balloon", "esp32-balloon-integration", "proteomics"],
    "classes": {
        "spatial_required": {"axes": {"spatial": "basic", "vision": "basic"}},
        "non_spatial": {"axes": {}},
    },
    "default_class_when_triggered": "spatial_required",
}
BENCH = {
    "gpt-6-astra": {"vision": "basic", "spatial": "basic"},
    "deepseek/deepseek-v4-flash": {"coding_class": "pro"},   # no spatial/vision
}
TIERS = {
    "tier/spatial-worker": {"candidates": ["gpt-6-astra-pro", "gpt-6-astra"]},
    "tier/coding-worker": {"candidates": ["deepseek/deepseek-v4-flash"]},
}


def test_mode_default_shadow():
    assert sc.mode(POLICY, exists=False) == "shadow"


def test_mode_config_enforce():
    assert sc.mode({**POLICY, "mode": "enforce"}, exists=False) == "enforce"


def test_kill_switch_forces_shadow_over_enforce():
    assert sc.mode({**POLICY, "mode": "enforce"}, exists=True) == "shadow"


def test_required_axes():
    assert sc.required_axes(POLICY, "spatial_required") == {"spatial": "basic",
                                                            "vision": "basic"}
    assert sc.required_axes(POLICY, "non_spatial") == {}
    assert sc.required_axes(POLICY, "unknown") == {}


def test_class_for_triggered_card():
    assert sc.class_for_triggered_card(POLICY, triggered=True, opted_out=False) \
        == "spatial_required"
    # a contradictory declaration (trigger + opt-out) fails CLOSED
    assert sc.class_for_triggered_card(POLICY, triggered=True, opted_out=True) \
        == "spatial_required"
    assert sc.class_for_triggered_card(POLICY, triggered=False, opted_out=False) \
        == "non_spatial"
    assert sc.class_for_triggered_card(POLICY, triggered=False, opted_out=True) \
        == "non_spatial"


def test_meets_undeclared_axis_fails_closed():
    # a model with no spatial axis does NOT meet a spatial floor
    assert not sc.meets({"spatial": "basic"}, {})
    assert not sc.meets({"spatial": "basic"}, {"spatial": "none"})
    assert sc.meets({"spatial": "basic"}, {"spatial": "basic"})
    assert sc.meets({"spatial": "basic"}, {"spatial": "strong"})
    assert sc.meets({}, {})  # no floor always passes


def test_lane_candidates_tier_and_concrete():
    assert sc.lane_candidates("tier/spatial-worker", TIERS) \
        == ["gpt-6-astra-pro", "gpt-6-astra"]
    assert sc.lane_candidates("deepseek/deepseek-v4-flash", TIERS) \
        == ["deepseek/deepseek-v4-flash"]
    assert sc.lane_candidates("", TIERS) == []


def test_capability_ok_spatial_vs_nonspatial_lane():
    axes = {"spatial": "basic", "vision": "basic"}
    # a spatial worker on its tier passes
    assert sc.capability_ok("tier/spatial-worker", axes, bench=BENCH, tiers=TIERS)
    # a worker pinned to a concrete non-spatial model fails (the 2026-10-17 case)
    assert not sc.capability_ok("deepseek/deepseek-v4-flash", axes,
                                bench=BENCH, tiers=TIERS)
    # a coding tier that resolves to a non-spatial model fails
    assert not sc.capability_ok("tier/coding-worker", axes, bench=BENCH, tiers=TIERS)


def test_capability_ok_requires_one_candidate_meets_all_axes():
    """Review Q1: a per-axis UNION must not pass when no single candidate does."""
    bench = {"A": {"vision": "basic"}, "B": {"spatial": "basic"}}
    tiers = {"tier/two": {"candidates": ["A", "B"]}}
    axes = {"spatial": "basic", "vision": "basic"}
    assert not sc.capability_ok("tier/two", axes, bench=bench, tiers=tiers)


def test_mode_kill_switch_hard_override_and_default_path():
    """Review Q2: the kill switch forces shadow; the standard file is honoured
    even when a custom kill_switch_file is configured."""
    assert sc.mode({"mode": "enforce"}, exists=True) == "shadow"
    assert sc.mode({"mode": "enforce"}, exists=False) == "enforce"
    env = {"kill_switch_file": "/nonexistent/custom", "mode": "enforce"}
    # exists=None checks BOTH the configured and the default path
    assert sc.mode(env, exists=False) == "enforce"


def test_required_axes_malformed_class_no_raise():
    """Review Q3: a malformed class entry must not raise."""
    assert sc.required_axes({"classes": {"spatial_required": "invalid"}},
                            "spatial_required") == {}
    assert sc.required_axes({"classes": "not-a-dict"}, "spatial_required") == {}


def test_scoped_boards():
    assert "balloon" in sc.scoped_boards(POLICY)
    assert "proteomics" in sc.scoped_boards(POLICY)


def test_class_for_triggered_card_coerces_bad_policy():
    """Review R9: a triggered card must never be non_spatial, even if the policy
    mis-sets default_class_when_triggered."""
    bad = {"default_class_when_triggered": "non_spatial"}
    assert sc.class_for_triggered_card(bad, triggered=True, opted_out=False) \
        == "spatial_required"
    empty = {"default_class_when_triggered": ""}
    assert sc.class_for_triggered_card(empty, triggered=True, opted_out=False) \
        == "spatial_required"


def test_load_bench_and_tiers_reads_repo_layout():
    """The resolver must find the repo assets (gpt-6-astra declares spatial)."""
    bench, tiers = sc.load_bench_and_tiers()
    assert "tier/spatial-worker" in tiers
    astra = bench.get("gpt-6-astra") or {}
    assert astra.get("spatial") == "basic"


def test_capability_ok_end_to_end_spatial_tier():
    """With the real registry, a spatial tier passes and a non-spatial concrete
    lane fails — the node-level contract."""
    bench, tiers = sc.load_bench_and_tiers()
    axes = {"spatial": "basic", "vision": "basic"}
    assert sc.capability_ok("tier/spatial-worker", axes, bench=bench, tiers=tiers)
    assert not sc.capability_ok("deepseek/deepseek-v4-flash", axes,
                                bench=bench, tiers=tiers)
