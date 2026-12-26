#!/usr/bin/env python3
"""RED-first contract: the OpenAI reviewer is a usable general FALLBACK.

Two defects kept the OpenAI (Codex/Astra) lane out of ordinary code reviews even
though it had quota (~4% used) and served:

  A1  `_codex_quota_used_frac()` read a missing `used_pct` from an ERRORED
      snapshot as 100% -> `_codex_review_mult() == +inf` -> OpenAI excluded from
      the general path. The bridge writes a partial snapshot (error + traffic)
      when the OAuth bridge can't read /wham/usage; a real lane must not be
      scored as exhausted on that basis.

  A2  `worker-reviewer-openai.tasks=[spatial_review,visual_review]` gated it to
      spatial/visual only. It must ALSO be eligible as the general code-review
      fallback (price-ranked, NOT designated-first) so that when the cheaper
      cross-family lanes are dead a genuine non-deepseek review still happens.
"""
from __future__ import annotations

import importlib.util
import pytest
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLEET = ROOT / "scripts" / "fleet"


def _ra():
    spec = importlib.util.spec_from_file_location("reviewer_assign", FLEET / "reviewer_assign.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _write_quota(monkeypatch, ra, tmp_path, payload):
    q = tmp_path / "codex_quota.json"
    q.write_text(json.dumps(payload))
    # _codex_quota_used_frac probes HERMES/bot then _HOME/bot; point HERMES at tmp.
    monkeypatch.setattr(ra, "HERMES", tmp_path)
    (tmp_path / "bot").mkdir(exist_ok=True)
    (tmp_path / "bot" / "codex_quota.json").write_text(json.dumps(payload))
    return q


# ── A1: errored-but-live snapshot must NOT be scored as exhausted ─────────────

def test_errored_snapshot_with_traffic_is_not_exhausted(monkeypatch, tmp_path):
    ra = _ra()
    _write_quota(monkeypatch, ra, tmp_path, {
        "source": "codex_quota_bridge",
        "error": "CodexAuthUnavailable: no openai-codex OAuth credential",
        # a live lane still shows traffic in the same snapshot
        "tokens_7d": 153_605_842, "calls_7d": 2683,
    })
    used = ra._codex_quota_used_frac()
    assert used is not None, "an errored-but-live snapshot must yield a usable fraction"
    assert used < 0.95, f"must not read as exhausted, got {used}"
    assert ra._codex_review_mult() != float("inf"), \
        "an errored-but-live snapshot must not fail-closed the OpenAI reviewer"


def test_missing_snapshot_still_fails_closed(monkeypatch, tmp_path):
    ra = _ra()
    monkeypatch.setattr(ra, "HERMES", tmp_path / "nowhere")
    monkeypatch.setattr(ra, "_HOME", tmp_path / "nowhere")
    assert ra._codex_quota_used_frac() is None
    assert ra._codex_review_mult() == float("inf"), \
        "no snapshot at all must still fail-closed (no false green)"


def test_real_used_pct_still_honored(monkeypatch, tmp_path):
    ra = _ra()
    _write_quota(monkeypatch, ra, tmp_path, {"used_pct": 4.0})
    assert abs(ra._codex_quota_used_frac() - 0.04) < 1e-9
    # headroom -> finite multiplier (allowed on the general path)
    assert ra._codex_review_mult() != float("inf")


# ── A2: OpenAI is an eligible general fallback, not spatial-only ──────────────

def test_task_ok_accepts_fallback_code_review():
    ra = _ra()
    p = {"family": "openai", "tasks": ["spatial_review", "visual_review"],
         "fallback_tasks": ["code_review"]}
    assert ra.task_ok(p, "spatial_review") is True
    assert ra.task_ok(p, "code_review") is True, "fallback task must be eligible"
    assert ra.task_ok(p, "visual_review") is True


def test_spatial_is_designated_but_code_review_is_not():
    ra = _ra()
    p = {"profile": "worker-reviewer-openai", "family": "openai", "cost_rank": 0,
         "tasks": ["spatial_review", "visual_review"], "fallback_tasks": ["code_review"]}
    spatial = ra._review_sort_key(p, "spatial_review", 1.0)
    code = ra._review_sort_key(p, "code_review", 1.0)
    assert spatial[0] == -1.0, "spatial must be designated-first"
    assert code[0] != -1.0, "code_review must be price-ranked, not designated"


def test_openai_is_fallback_behind_a_cheaper_live_family():
    ra = _ra()
    profiles = [
        {"profile": "worker-reviewer-kimi", "family": "moonshot", "cost_rank": 4,
         "capability": "pro", "cost_per_m": 0.2},
        {"profile": "worker-reviewer-openai", "family": "openai", "cost_rank": 0,
         "capability": "pro", "cost_per_m": 0.0,
         "tasks": ["spatial_review", "visual_review"], "fallback_tasks": ["code_review"]},
    ]
    live = {"worker-reviewer-kimi", "worker-reviewer-openai"}
    prov = set(live)
    # A cheaper live cross-family lane wins for a general review...
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="code_review", provisioned=prov,
                     codex_mult=1.0) == "worker-reviewer-kimi"
    # ...but when the cheaper lane is dead, OpenAI is the genuine fallback.
    assert ra.choose(profiles, "deepseek", {"worker-reviewer-openai"}, "risky", None,
                     task="code_review", provisioned=prov,
                     codex_mult=1.0) == "worker-reviewer-openai"
    # ...and OpenAI is always designated for a spatial review.
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="spatial_review", provisioned=prov,
                     codex_mult=1.0) == "worker-reviewer-openai"


def test_openai_ineligible_for_general_without_headroom():
    ra = _ra()
    profiles = [
        {"profile": "worker-reviewer-openai", "family": "openai", "cost_rank": 0,
         "capability": "pro", "cost_per_m": 0.0,
         "tasks": ["spatial_review"], "fallback_tasks": ["code_review"]},
    ]
    live = {"worker-reviewer-openai"}
    inf = float("inf")
    # Exhausted window -> NOT eligible for the general path (fail-closed)...
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="code_review", provisioned=live, codex_mult=inf) == ""
    # ...but the spatial designation is unconditional.
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="spatial_review", provisioned=live,
                     codex_mult=inf) == "worker-reviewer-openai"


def test_malformed_counters_fail_closed(monkeypatch, tmp_path):
    """Malformed counters must fail CLOSED (None), not raise (review R2/R3)."""
    ra = _ra()
    for bad in ("not-a-number", 1e309, -5, True, 3.5):
        _write_quota(monkeypatch, ra, tmp_path, {
            "error": "CodexAuthUnavailable", "tokens_7d": bad, "calls_7d": 0})
        assert ra._codex_quota_used_frac() is None, bad
        assert ra._codex_review_mult() == float("inf"), bad


def test_nonfinite_and_bad_pct_fail_closed(monkeypatch, tmp_path):
    ra = _ra()
    for bad in (float("inf"), float("-inf"), float("nan"), True, "x", -100, 10**400):
        _write_quota(monkeypatch, ra, tmp_path, {"used_pct": bad})
        got = ra._codex_quota_used_frac()
        # inf/nan/bool/str/negative/huge are not a valid percentage -> None (no crash)
        assert got is None, (bad, got)


def test_present_invalid_pct_does_not_fall_through(monkeypatch, tmp_path):
    """An EXPLICITLY invalid used_pct must fail CLOSED, not use the traffic path
    (which would wrongly enable the lane). (review R4)"""
    ra = _ra()
    for bad in (True, -100, "invalid", float("inf"), 10**400):
        _write_quota(monkeypatch, ra, tmp_path, {
            "used_pct": bad, "error": "x", "tokens_7d": 1_000_000, "calls_7d": 5})
        assert ra._codex_quota_used_frac() is None, bad


def test_absent_pct_uses_degraded_path(monkeypatch, tmp_path):
    """An ABSENT used_pct (errored bridge) WITH live traffic uses the degraded
    path (available), which is the whole point of A1."""
    ra = _ra()
    _write_quota(monkeypatch, ra, tmp_path, {
        "error": "CodexAuthUnavailable", "tokens_7d": 1_000_000, "calls_7d": 5})
    assert ra._codex_quota_used_frac() == ra._CODEX_DEGRADED_USED_FRAC


def test_negative_counter_does_not_enable_degraded_path(monkeypatch, tmp_path):
    ra = _ra()
    _write_quota(monkeypatch, ra, tmp_path, {
        "error": "x", "tokens_7d": -5, "calls_7d": -1})
    assert ra._codex_quota_used_frac() is None


def test_non_openai_fallback_task_is_eligible():
    """A non-OpenAI profile's `fallback_tasks` match is eligible (not designated)."""
    ra = _ra()
    profiles = [
        {"profile": "worker-reviewer-kimi", "family": "moonshot", "cost_rank": 4,
         "capability": "pro", "cost_per_m": 0.2,
         "tasks": ["spatial_review"], "fallback_tasks": ["code_review"]},
    ]
    live = {"worker-reviewer-kimi"}
    # matches the fallback task -> eligible, price-ranked (chosen)
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="code_review", provisioned=live) == "worker-reviewer-kimi"
    # an UNRELATED task is not eligible (only spatial + the code_review fallback)
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="visual_review", provisioned=live) == ""


def test_openai_fallback_task_requires_quota():
    ra = _ra()
    profiles = [
        {"profile": "worker-reviewer-openai", "family": "openai", "cost_rank": 0,
         "capability": "pro", "cost_per_m": 0.0,
         "tasks": ["spatial_review"], "fallback_tasks": ["code_review"]},
    ]
    live = {"worker-reviewer-openai"}
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="code_review", provisioned=live,
                     codex_mult=1.0) == "worker-reviewer-openai"
    assert ra.choose(profiles, "deepseek", live, "risky", None,
                     task="code_review", provisioned=live,
                     codex_mult=float("inf")) == ""


if __name__ == "__main__":
    import sys as _sys
    raise SystemExit(pytest.main([__file__, "-q"]) if (_sys.modules.get("pytest")) else 0)
