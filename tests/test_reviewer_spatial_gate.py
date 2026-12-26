#!/usr/bin/env python3
"""The OpenAI (spatial) reviewer is gated to spatial reviews only."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("reviewer_assign", HERE / "reviewer_assign.py")
ra = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ra)

PROFILES = [
    {"profile": "worker-reviewer-glm", "family": "zhipu", "model": "glm-5.3",
     "cost_rank": 1, "capability": "pro", "cost_per_m": 0.0},
    {"profile": "worker-reviewer-openai", "family": "openai", "model": "gpt-6-astra",
     "cost_rank": 0, "capability": "pro", "cost_per_m": 0.0, "tasks": ["spatial_review"]},
]
LIVE = {"worker-reviewer-glm", "worker-reviewer-openai"}


def test_task_ok_general_vs_restricted():
    assert ra.task_ok(PROFILES[0], None) is True          # no tasks -> general
    assert ra.task_ok(PROFILES[1], None) is False         # restricted, no task
    assert ra.task_ok(PROFILES[1], "spatial_review") is True
    assert ra.task_ok(PROFILES[1], "code_review") is False


def test_spatial_review_selects_openai():
    assert ra.choose(PROFILES, "deepseek", LIVE, "simple", None,
                     task="spatial_review") == "worker-reviewer-openai"


def test_ordinary_review_never_selects_openai():
    assert ra.choose(PROFILES, "deepseek", LIVE, "simple", None) == "worker-reviewer-glm"


def test_openai_author_excludes_openai_reviewer():
    assert ra.choose(PROFILES, "openai", LIVE, "simple", None,
                     task="spatial_review") == "worker-reviewer-glm"


def test_markers_use_the_task_gate():
    markers = ra.choose_markers(PROFILES, "deepseek", LIVE, "simple", None,
                                task="spatial_review")
    assert markers["reviewer"] == "openai"


# ── price-based quota backoff (2026-10-10) ─────────────────────────────────
INF = float("inf")


def test_openai_not_eligible_for_general_when_exhausted():
    # fail-closed: an exhausted window (mult=inf) removes openai from the
    # GENERAL path, but the spatial path stays unconditional.
    assert ra.choose(PROFILES, "deepseek", LIVE, "simple", None,
                     codex_mult=INF) == "worker-reviewer-glm"
    assert ra.choose(PROFILES, "deepseek", LIVE, "simple", None,
                     task="spatial_review", codex_mult=INF) == "worker-reviewer-openai"


def test_openai_eligible_for_general_with_headroom():
    # finite headroom -> openai is ALLOWED on the general path (price-gated,
    # not hard-excluded). With no cheaper free lane present it is selected.
    only = [PROFILES[1]]
    assert ra.choose(only, "deepseek", LIVE, "simple", None,
                     codex_mult=1.0) == "worker-reviewer-openai"
    # ...and a cheaper free lane still wins (glm cost 0.0 < floor*mult).
    assert ra.choose(PROFILES, "deepseek", LIVE, "simple", None,
                     codex_mult=1.0) == "worker-reviewer-glm"


def test_review_sort_key_backs_off_with_quota():
    oa = PROFILES[1]
    # 2026-10-16 (pr/xfamily-openai-fallback): OpenAI is a true general FALLBACK
    # — on the general path it sorts LAST (a large finite sentinel) so any real
    # cross-family lane wins; it is excluded (+inf) only when the window is
    # exhausted. It is DESIGNATED-first (-1.0) for its spatial task.
    fallback_ample = ra._review_sort_key(oa, None, 1.0)[0]
    fallback_full = ra._review_sort_key(oa, None, 50.0)[0]
    excluded = ra._review_sort_key(oa, None, float("inf"))[0]
    spatial = ra._review_sort_key(oa, "spatial_review", 50.0)[0]
    assert fallback_ample == fallback_full, "fallback key is constant while finite"
    assert fallback_ample > 1.0        # sorts AFTER any real lane
    assert excluded == float("inf")    # exhausted -> excluded
    assert spatial < 0.0               # spatial is always designated-first


def test_codex_review_mult_curve(monkeypatch=None):
    _saved = ra._codex_quota_used_frac
    try:
        ra._codex_quota_used_frac = lambda: 0.10
        assert ra._codex_review_mult() == 1.0            # ample
        ra._codex_quota_used_frac = lambda: 0.90
        assert ra._codex_review_mult() > 1.0             # backing off
        ra._codex_quota_used_frac = lambda: 0.96
        assert ra._codex_review_mult() == INF            # hard_cap
        ra._codex_quota_used_frac = lambda: None
        assert ra._codex_review_mult() == INF            # fail-closed
    finally:
        ra._codex_quota_used_frac = _saved


def test_codex_mult_unreadable_is_fail_closed():
    _saved = ra._codex_quota_used_frac
    try:
        ra._codex_quota_used_frac = lambda: None
        assert not __import__("math").isfinite(ra._codex_review_mult())
    finally:
        ra._codex_quota_used_frac = _saved
