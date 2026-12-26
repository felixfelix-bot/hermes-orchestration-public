"""Tests for the pluggable Kev decision backends and cache key."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import kev_backends as kb  # noqa: E402


def _cand(model, cost, score, **extra):
    base = {"model": model, "cost_per_m": cost, "score": score,
            "provider": "deepseek", "band": "standard"}
    base.update(extra)
    return base


def test_single_candidate_is_deterministic_single():
    cands = [_cand("only/one", 0.01, 10)]
    resp = kb.deterministic_answers(cands, {"band": "standard"})
    assert resp["answers"]["best_model"]["choice"] == "only/one"
    assert resp["_source"] == "deterministic_single"
    assert kb.should_use_llm(cands, {"band": "standard"}) is False


def test_economy_is_price_first():
    cands = [_cand("cheap", 0.01, 10), _cand("strong", 0.40, 20)]
    chosen = kb.deterministic_choice(cands, {"band": "economy"})
    assert chosen["model"] == "cheap"


def test_premium_is_quality_first():
    cands = [_cand("cheap", 0.01, 10), _cand("strong", 0.40, 20)]
    chosen = kb.deterministic_choice(cands, {"band": "premium"})
    assert chosen["model"] == "strong"


def test_visual_tier_order_wins():
    cands = [_cand("astra", 0.50, 10), _cand("cheaper", 0.01, 20)]
    chosen = kb.deterministic_choice(
        cands, {"band": "standard", "tier_order_first": True})
    assert chosen["model"] == "astra"


def test_clear_gap_does_not_ask_llm():
    cands = [_cand("a", 0.01, 20), _cand("b", 0.02, 10)]
    assert kb.normalized_score_gap(cands) >= 0.10
    assert kb.should_use_llm(cands, {"band": "standard"},
                             {"mode": "ambiguous",
                              "ambiguous_threshold": 0.10,
                              "premium_always_llm": True}) is False


def test_equal_scores_are_ambiguous():
    cands = [_cand("a", 0.01, 10), _cand("b", 0.02, 10)]
    assert kb.should_use_llm(cands, {"band": "standard"},
                             {"mode": "ambiguous",
                              "ambiguous_threshold": 0.10,
                              "premium_always_llm": True}) is True


def test_premium_always_asks_llm_when_multiple():
    cands = [_cand("a", 0.01, 20), _cand("b", 0.02, 10)]
    assert kb.should_use_llm(cands, {"band": "premium"},
                             {"mode": "ambiguous",
                              "ambiguous_threshold": 0.10,
                              "premium_always_llm": True}) is True


def test_validate_answers_rejects_ineligible():
    ok = {"answers": {"best_model": {"choice": "a"}}}
    assert kb.validate_answers(ok, ["a", "b"]) is True
    assert kb.validate_answers(ok, ["b"]) is False
    assert kb.validate_answers(None, ["a"]) is False


def test_extract_answers_accepts_wrapper_and_top_level():
    wrapped = {"answers": {"best_model": {"choice": "a"}}}
    assert kb._extract_answers(wrapped)["best_model"]["choice"] == "a"
    top = {"best_model": {"choice": "a"}, "quality_margin": {"score": 1}}
    assert kb._extract_answers(top)["best_model"]["choice"] == "a"


def test_cache_key_changes_with_price_and_candidates():
    row = {"card_content_hash": "abc", "review_required": True,
           "priority": 3}
    band = {"band": "standard", "requested_band": "standard"}
    c1 = [_cand("a", 0.01, 10), _cand("b", 0.02, 10)]
    c2 = [_cand("a", 0.02, 10), _cand("b", 0.02, 10)]
    k1 = kb.decision_cache_key(row, c1, band, {"prompt_version": "v1"})
    k2 = kb.decision_cache_key(row, c2, band, {"prompt_version": "v1"})
    assert k1 != k2
    assert k1 == kb.decision_cache_key(row, c1, band, {"prompt_version": "v1"})
    assert k1 != kb.decision_cache_key(row, c1, band, {"prompt_version": "v2"})
