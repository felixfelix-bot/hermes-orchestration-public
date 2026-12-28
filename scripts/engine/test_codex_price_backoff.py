#!/usr/bin/env python3
"""Unit tests for the OpenAI Codex general-workhorse pricing (2026-10-08).

`_codex_scarcity` is the continuous price for the openai_codex lane: a
`price_skew` (<1) while the weekly window is plentiful so general work prefers
OpenAI, rising on the shared `quota_scarcity_mult` curve as it fills, `+inf` at
the hard cap, and 1.0 for a pinned spatial/vision request (the reserve).

Pure + hermetic: knobs and used_frac are monkeypatched, no live files.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import flat_router  # noqa: E402

KNOBS = {
    "enabled": True,
    "price_skew": 0.5,
    "quota_backoff": {"enabled": True, "start": 0.55, "gain": 40.0,
                      "exponent": 2.0, "ceiling": 1000000.0},
    "hard_cap": 0.95,
    "spatial_exempt": True,
}


def _arm(monkeypatch, used, knobs=None):
    monkeypatch.setattr(flat_router, "_codex_knobs", lambda: dict(knobs or KNOBS))
    monkeypatch.setattr(flat_router, "_codex_used_frac", lambda: used)
    # ensure the kill-switch path does not exist
    monkeypatch.setattr(flat_router, "_CODEX_BACKOFF_OFF",
                        "/tmp/definitely-not-present-codex-off")


def test_cheap_when_plentiful(monkeypatch):
    _arm(monkeypatch, 0.30)
    m = flat_router._codex_scarcity(flat_router.GENERAL_ALIAS)
    assert m == 0.5, m            # skew only, below the backoff start


def test_at_start_still_skewed(monkeypatch):
    _arm(monkeypatch, 0.55)
    assert flat_router._codex_scarcity(flat_router.GENERAL_ALIAS) == 0.5


def test_rises_monotonically_as_window_fills(monkeypatch):
    vals = []
    for u in (0.60, 0.70, 0.80, 0.90):
        _arm(monkeypatch, u)
        vals.append(flat_router._codex_scarcity(flat_router.GENERAL_ALIAS))
    assert vals == sorted(vals), vals
    assert vals[-1] > 0.5


def test_spatial_request_is_exempt(monkeypatch):
    # a SPATIAL request keeps the floor even when the general lane is backed off
    _arm(monkeypatch, 0.90)
    assert flat_router._codex_scarcity("gpt-6-astra", spatial=True) == 1.0
    assert flat_router._codex_scarcity(flat_router.GENERAL_ALIAS) > 1.0


def test_non_spatial_pin_is_not_exempt(monkeypatch):
    # 2026-10-19 (D-128 F5): a non-spatial request that explicitly pins an
    # OpenAI model still pays the backoff — the reserve is for spatial work.
    _arm(monkeypatch, 0.90)
    assert flat_router._codex_scarcity("gpt-6-astra", spatial=False) > 1.0


def test_non_spatial_pin_hits_the_hard_cap(monkeypatch):
    _arm(monkeypatch, 0.96)
    assert flat_router._codex_scarcity("gpt-6-astra", spatial=False) == float("inf")
    assert flat_router._codex_scarcity("gpt-6-astra", spatial=True) == 1.0


def test_tier_is_spatial_classification():
    spatial = {"min_vision": "basic", "min_spatial": "basic"}
    assert flat_router._tier_is_spatial(spatial)
    assert flat_router._tier_is_spatial({"min_schematic": "basic"})
    assert flat_router._tier_is_spatial({"min_chart": "basic"})
    assert not flat_router._tier_is_spatial({"min_coding_class": "solid"})
    assert not flat_router._tier_is_spatial(None)


def test_resolution_passes_the_request_class_to_pricing(monkeypatch):
    seen = []
    tier = {"candidates": ["gpt-6-astra"], "resolution": "listed",
            "min_vision": "basic", "min_spatial": "basic"}
    other = {"candidates": ["glm-5.3"], "resolution": "listed"}

    class Cand:
        name = "openai_codex"
        effective_cost = 0.001
        dispatch_fn = lambda *a, **k: None

    def fake_select(model, task_type="coding", spatial=False, **kw):
        seen.append((model, spatial))
        return [Cand()]

    monkeypatch.setattr(flat_router, "_tier_registry",
                        lambda: ({"tiers": {"tier/vision-plot": tier,
                                            "tier/coding-worker": other}},
                                 {}))
    monkeypatch.setattr(flat_router, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(flat_router, "_model_passes_benchmarks",
                        lambda *a, **k: None)
    monkeypatch.setattr(flat_router, "_model_empty_rate",
                        lambda *a, **k: (0.0, 0))
    monkeypatch.setattr(flat_router, "select_provider", fake_select)

    flat_router._tier_resolve_uncached("tier/vision-plot")
    flat_router._tier_resolve_uncached("tier/coding-worker")
    assert seen == [("gpt-6-astra", True), ("glm-5.3", False)], seen


def test_hard_cap_is_exhaustion(monkeypatch):
    _arm(monkeypatch, 0.96)
    assert flat_router._codex_scarcity(flat_router.GENERAL_ALIAS) == float("inf")


def test_disabled_is_identity(monkeypatch):
    _arm(monkeypatch, 0.90, knobs={**KNOBS, "enabled": False})
    assert flat_router._codex_scarcity(flat_router.GENERAL_ALIAS) == 1.0


def test_kill_switch_is_identity(monkeypatch, tmp_path):
    flag = tmp_path / ".disable_codex_price_backoff"
    flag.write_text("")
    monkeypatch.setattr(flat_router, "_codex_knobs", lambda: dict(KNOBS))
    monkeypatch.setattr(flat_router, "_codex_used_frac", lambda: 0.90)
    monkeypatch.setattr(flat_router, "_CODEX_BACKOFF_OFF", str(flag))
    assert flat_router._codex_scarcity(flat_router.GENERAL_ALIAS) == 1.0


def test_general_alias_is_deepseek_only():
    # 2026-10-10: OpenAI is strictly spatial/vision/review. The general alias
    # must NOT be declared on the openai_codex lane, so general work can never
    # select gpt-6-astra; DeepSeek remains the general workhorse.
    assert flat_router.GENERAL_ALIAS in flat_router.PROVIDER_MODELS["deepseek"]
    assert flat_router.GENERAL_ALIAS not in flat_router.PROVIDER_MODELS["openai_codex"]
