#!/usr/bin/env python3
"""Shared deterministic model ranking, numeric scores, bang-for-buck, guardrails."""
from __future__ import annotations

import copy
import json
import math
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts" / "fleet",
          ROOT / "scripts" / "engine" / "src",
          ROOT / "scripts" / "engine"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import model_ranking as mr  # noqa: E402
import kev_backends as kb  # noqa: E402
import kev_model_policy as kp  # noqa: E402

M1214 = "deepseek/deepseek-v4.1-flash-1214"
M1017 = "deepseek/deepseek-v4.1-flash-1017"
MFLASH = "deepseek/deepseek-flash"


def _bench_doc():
    return yaml.safe_load(
        (ROOT / "state" / "fleet" / "model_benchmarks.yaml").read_text())["models"]


def _cand(model, cost, score=20.0, **extra):
    base = {"model": model, "cost_per_m": cost, "score": score,
            "provider": "deepseek", "band": "standard"}
    base.update(extra)
    return base


def test_numeric_quality_scores_exist_with_provenance_and_1214_outranks_1017():
    bench = _bench_doc()
    for model in (M1214, M1017, MFLASH):
        q = bench[model].get("quality_scores") or {}
        assert q.get("version") == 1
        assert q.get("scale") == "normalized_0_1_pass_rate"
        assert q.get("method") == "hard_canary_pass_rate_v1"
        assert q.get("measured")
        assert q.get("confidence")
        assert q.get("source")
        axes = q.get("axes") or {}
        assert axes, model
        for val in axes.values():
            assert 0.0 <= float(val) <= 1.0
    a1214 = bench[M1214]["quality_scores"]["axes"]
    a1017 = bench[M1017]["quality_scores"]["axes"]
    assert a1214["math"] > a1017["math"]
    comp1214 = sum(a1214.values()) / len(a1214)
    comp1017 = sum(a1017.values()) / len(a1017)
    assert comp1214 > comp1017
    assert bench[M1214]["supersedes"] == [M1017, MFLASH]


def test_bang_for_buck_and_headroom_metrics_are_derived_runtime():
    bench = _bench_doc()
    cands = [_cand(M1214, 0.12, 20.0), _cand(M1017, 0.10, 20.0),
             _cand("unknown/no-score", 0.05, 20.0)]
    floor = {"math": "basic", "coding": "pro", "data_analysis": "strong"}
    mr.attach_metrics(cands, bench=bench, floor=floor)
    c1214, c1017, cunknown = cands
    assert c1214["quality_score"] > c1017["quality_score"]
    assert c1214["bang_for_buck"]["math"] == pytest.approx(
        c1214["quality_axes"]["math"] / 0.12)
    assert c1214["composite_efficiency"] == pytest.approx(
        c1214["quality_score"] / 0.12)
    assert c1214["efficiency_available"] is True
    assert c1214["quality_meta"]["method"] == "hard_canary_pass_rate_v1"
    # 1214's math score exceeds the floor; 1017 sits below floor -> 0 headroom.
    assert c1214["headroom_per_dollar"]["math"] > 0
    assert c1017["headroom_per_dollar"]["math"] == 0.0
    # Missing numeric scores are never imputed into efficiency wins.
    assert cunknown["quality_score"] is None
    assert cunknown["bang_for_buck"] == {}
    assert cunknown["efficiency_available"] is False


def test_snapshot_dominance_tolerance_and_warnings():
    bench = _bench_doc()
    same = [_cand(M1214, 0.05), _cand(M1017, 0.05)]
    kept, dropped = mr.apply_snapshot_dominance_with_dropped(
        same, bench=bench, tolerance=0.05)
    assert [c["model"] for c in kept] == [M1214]
    assert dropped == {M1017: M1214}
    # Within 5% tolerance (0.052 <= 0.05*1.05) -> dominated.
    within = [_cand(M1214, 0.052), _cand(M1017, 0.05)]
    kept, dropped = mr.apply_snapshot_dominance_with_dropped(
        within, bench=bench, tolerance=0.05)
    assert [c["model"] for c in kept] == [M1214] and dropped
    # Outside tolerance -> both remain eligible.
    outside = [_cand(M1214, 0.06), _cand(M1017, 0.05)]
    kept, dropped = mr.apply_snapshot_dominance_with_dropped(
        outside, bench=bench, tolerance=0.05)
    assert {c["model"] for c in kept} == {M1214, M1017} and not dropped
    # If 1214 is not deliverable (absent), 1017 remains available.
    kept, dropped = mr.apply_snapshot_dominance_with_dropped(
        [_cand(M1017, 0.05)], bench=bench, tolerance=0.05)
    assert [c["model"] for c in kept] == [M1017] and not dropped
    # Warn if a superseded snapshot is selected while successor eligible/near.
    warns = mr.superseded_warnings(M1017, same, bench=bench, tolerance=0.05)
    assert warns and warns[0]["successor"] == M1214
    assert mr.superseded_warnings(M1214, same, bench=bench, tolerance=0.05) == []


def test_equal_cost_prefers_higher_numeric_quality_then_discrete_then_order():
    bench = _bench_doc()
    a = _cand(M1214, 0.05, 20.0)
    b = _cand(M1017, 0.05, 20.0)
    mr.attach_metrics([a, b], bench=bench)
    # Numeric scores break equal cost/discrete-score ties.
    chosen, reason = mr.select_candidate([b, a], {"band": "economy"},
                                         {"selection": {}})
    assert chosen["model"] == M1214
    assert reason == "equal_cost_higher_score"
    # Without numeric scores, higher discrete score wins.
    x = _cand("x/low", 0.05, 10.0)
    y = _cand("y/high", 0.05, 30.0)
    chosen, _ = mr.select_candidate([x, y], {"band": "economy"})
    assert chosen["model"] == "y/high"
    # Exact ties preserve registry candidate order.
    p = _cand("p/first", 0.05, 20.0)
    q = _cand("q/second", 0.05, 20.0)
    chosen, _ = mr.select_candidate([q, p], {"band": "premium"})
    assert chosen["model"] == "q/second"


def test_economy_near_zero_upgrade_only_when_strictly_better_and_cheap():
    bench = _bench_doc()
    cheap = _cand(M1017, 0.100, 20.0)
    better = _cand(M1214, 0.101, 20.0)
    mr.attach_metrics([cheap, better], bench=bench)
    cfg = {"selection": {"economy_upgrade_max_premium": 0.02}}
    chosen, reason = mr.select_candidate([cheap, better], {"band": "economy"},
                                         cfg)
    assert chosen["model"] == M1214  # 1% premium <= 2%, strictly higher quality
    assert reason == "economy_near_cost_upgrade"
    far = _cand(M1214, 0.20, 20.0)
    mr.attach_metrics([cheap, far], bench=bench)
    chosen, reason = mr.select_candidate([cheap, far], {"band": "economy"}, cfg)
    assert chosen["model"] == M1017 and reason == "economy_cheapest"
    same_quality = _cand("same/q", 0.101, 20.0)
    mr.attach_metrics([cheap, same_quality], bench=bench)
    chosen, _ = mr.select_candidate([cheap, same_quality], {"band": "economy"},
                                    cfg)
    assert chosen["model"] == M1017


def test_standard_bounded_upgrade_premium_quality_and_equal_cost():
    cheap = _cand("cheap/one", 0.100, 0.40)
    strong = _cand("strong/two", 0.120, 0.80)
    chosen, reason = mr.select_candidate([cheap, strong], {"band": "standard"})
    assert chosen["model"] == "strong/two" and reason == "bounded_upgrade"
    far = _cand("strong/far", 0.200, 0.90)
    chosen, _ = mr.select_candidate([cheap, far], {"band": "standard"})
    assert chosen["model"] == "cheap/one"
    cheap80 = _cand("cheap80", 0.110, 0.80)
    close = _cand("slightly", 0.115, 0.82)
    chosen, _ = mr.select_candidate([cheap80, close], {"band": "standard"})
    assert chosen["model"] == "cheap80"
    # Premium is quality-first regardless of bounded-upgrade rule.
    chosen, reason = mr.select_candidate([cheap, far], {"band": "premium"})
    assert chosen["model"] == "strong/far" and reason == "premium_quality"
    # Equal cost with higher quality wins even without numeric scores.
    a = _cand("same/low", 0.05, 10.0)
    b = _cand("same/high", 0.05, 20.0)
    chosen, reason = mr.select_candidate([a, b], {"band": "standard"})
    assert chosen["model"] == "same/high"


def test_kev_backends_delegates_shared_ranker_and_keeps_policy():
    cands = [_cand("cheap", 0.100, 0.40), _cand("strong", 0.120, 0.80)]
    assert kb.choose_candidate(cands, {"band": "standard"})["model"] == "strong"
    assert kb.choose_candidate(cands, {"band": "economy"})["model"] == "cheap"
    assert kb.choose_candidate(cands, {"band": "premium"})["model"] == "strong"
    assert kb.select_candidate(cands, {"band": "standard"})[1] == "bounded_upgrade"


def test_recommend_model_rejects_dominated_kev_choice_and_logs_metrics(
        monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "LOG", tmp_path / "routing.jsonl")
    bench = _bench_doc()
    monkeypatch.setattr(kp, "_bench", lambda: bench)
    cands = [_cand(M1214, 0.05, 20.0), _cand(M1017, 0.05, 20.0)]
    for c in cands:
        mr.attach_metrics([c], bench=bench)
    # Simulate a builder result where 1017 is listed as dominated (defense in
    # depth: even if passed, the shared ranker/guardrail must not choose it).
    band_info = {"band": "standard", "dominated_models": {M1017: M1214}}
    rec = kp.recommend_model(
        {"board": "b", "task_id": "t_dom", "task_class": "coding",
         "priority": 2},
        config={"no_cache": True, "kev_model": "x", "kev_timeout_ms": 100},
        decide_fn=lambda *a, **k: {"answers": {
            "best_model": {"type": "choice", "choice": M1017}}},
        candidates_fn=lambda tier, prio, cls: cands,
    )
    assert rec["chosen_model"] == M1214
    assert rec["fallback_reason"] == "kev_choice_dominated"
    assert rec["deterministic_model"] == M1214
    assert rec["dominated_models"] == {M1017: M1214}
    assert rec["kev_agreement"] is True
    assert rec["selection_reason"] == rec["deterministic_reason"]
    assert rec["quality_score"] is not None
    assert rec["bang_for_buck"]
    assert rec["headroom_per_dollar"] is not None
    assert rec["candidate_details"][0]["quality_score"] is not None
    # Unknown/out-of-band Kev choice also falls back deterministically.
    rec2 = kp.recommend_model(
        {"board": "b", "task_id": "t_bad", "task_class": "coding",
         "priority": 2},
        config={"no_cache": True, "kev_model": "x", "kev_timeout_ms": 100},
        decide_fn=lambda *a, **k: {"answers": {
            "best_model": {"type": "choice", "choice": "not/allowed"}}},
        candidates_fn=lambda tier, prio, cls: cands,
    )
    assert rec2["chosen_model"] == M1214
    assert rec2["fallback_reason"] == "kev_choice_out_of_band"


def test_flat_router_tier_resolution_uses_dominance_equal_cost_and_metrics(
        monkeypatch, tmp_path):
    import types
    import flat_router as fr
    bench_models = _bench_doc()
    cfg = {
        "dominance_cost_tolerance": 0.05,
        "empty_rate_window_hours": 6,
        "empty_rate_min_samples": 50,
        "tiers": {"tier/test": {
            "min_context": 262144, "min_coding_class": "pro",
            "min_tool_use": "strong", "min_reasoning": "solid",
            "max_empty_rate": 0.01,
            "candidates": [M1214, M1017],
        }},
    }
    bench = {"models": bench_models}
    costs = {M1214: 0.05, M1017: 0.05}

    def fake_select(model, **kwargs):
        if model not in costs or costs[model] is None:
            return [types.SimpleNamespace(
                name="fallback", effective_cost=float("inf"))]
        return [types.SimpleNamespace(
            name="prov", effective_cost=costs[model],
            dispatch_fn=lambda *a, **k: True)]

    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_passes_benchmarks",
                        lambda model, tier, bench: None)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))
    monkeypatch.setattr(fr, "_model_latency_stats", lambda *a, **k: (None, 0))
    monkeypatch.setattr(fr, "select_provider", fake_select)
    monkeypatch.setattr(fr, "_lane_has_key", lambda n: True)
    monkeypatch.setattr(fr, "_tier_log_resolution", lambda *a, **k: None)

    model, reason, cost, considered = fr._tier_resolve_uncached("tier/test")
    assert model == M1214
    assert reason == "dominance"
    dropped = [c for c in considered if c.get("model") == M1017][0]
    assert dropped.get("rejected") == "snapshot_dominated"
    assert dropped.get("dominated_by") == M1214
    chosen = [c for c in considered if c.get("model") == M1214][0]
    assert chosen.get("chosen") == "dominance"
    assert chosen.get("quality_score") is not None
    assert chosen.get("bang_for_buck")
    assert chosen.get("composite_efficiency") is not None

    # 1214 outside 5% tolerance: both remain, cheapest 1017 wins.
    costs[M1214] = 0.20
    model, reason, cost, considered = fr._tier_resolve_uncached("tier/test")
    assert model == M1017
    assert reason == "cheapest_qualified"
    assert {c["model"] for c in considered
            if not c.get("rejected")} == {M1214, M1017}

    # 1214 undeliverable: 1017 remains eligible.
    costs[M1214] = None
    costs[M1017] = 0.05
    model, reason, cost, considered = fr._tier_resolve_uncached("tier/test")
    assert model == M1017 and reason == "cheapest_qualified"

    # Missing numeric score: no imputed efficiency, registry order on tie.
    cfg["tiers"]["tier/test"]["candidates"] = ["alpha/one", "beta/two"]
    bench["models"] = {
        "alpha/one": {"context_window": 1048576, "coding_class": "pro",
                      "tool_use": "strong", "reasoning": "solid"},
        "beta/two": {"context_window": 1048576, "coding_class": "pro",
                     "tool_use": "strong", "reasoning": "solid"},
    }
    costs.clear()
    costs.update({"alpha/one": 0.05, "beta/two": 0.05})
    model, reason, cost, considered = fr._tier_resolve_uncached("tier/test")
    assert model == "alpha/one"
    choice = [c for c in considered if c.get("model") == "alpha/one"][0]
    assert choice.get("quality_score") is None
    assert choice.get("bang_for_buck") == {}
    assert choice.get("efficiency_available") is False
