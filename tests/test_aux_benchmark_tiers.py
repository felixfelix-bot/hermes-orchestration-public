#!/usr/bin/env python3
"""Auxiliary benchmark-floor tier resolution (replaces hard model pins)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "engine" / "flat_router.py"


@pytest.fixture(scope="module")
def fr():
    spec = importlib.util.spec_from_file_location("flat_router_aux_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    yield mod


def _cfg(extra=None):
    tier = {
        "resolution": "cheapest",
        "min_context": 1_000_000,
        "min_reasoning": "solid",
        "max_empty_rate": 0.01,
        "max_cost_per_m": 0.20,
        "fallback_policy": "fail_closed",
        "candidates": ["m-good", "m-cheap", "m-low"],
    }
    if extra:
        tier.update(extra)
    return {"tiers": {"tier/compression-test": tier},
            "empty_rate_window_hours": 6, "empty_rate_min_samples": 50}


def _bench():
    return {"models": {
        "m-good": {"context_window": 1_048_576, "coding_class": "pro",
                   "tool_use": "strong", "reasoning": "solid"},
        "m-cheap": {"context_window": 1_048_576, "coding_class": "pro",
                    "tool_use": "strong", "reasoning": "solid"},
        "m-low": {"context_window": 262_144, "coding_class": "pro",
                  "tool_use": "strong", "reasoning": "basic"},
    }}


def _setup(fr, monkeypatch, costs):
    monkeypatch.setattr(fr, "_tier_registry", lambda: (_cfg(), _bench()))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))

    def fake_select(model, **kwargs):
        cost = costs.get(model)
        if cost is None:
            return [fr.ProviderCandidate(name="fallback", model=model,
                                         effective_cost=float("inf"),
                                         dispatch_fn=lambda *a: None,
                                         reason="no healthy")] if False else []
        return [fr.ProviderCandidate(name=model, model=model,
                                     effective_cost=cost,
                                     dispatch_fn=lambda *a: True, reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)


def test_context_and_reasoning_floors_exclude_below_floor(fr, monkeypatch):
    _setup(fr, monkeypatch, {"m-good": 0.10, "m-cheap": 0.05, "m-low": 0.01})
    model, reason, cost, considered = fr._tier_resolve_uncached("tier/compression-test")
    assert model == "m-cheap"
    assert reason == "cheapest_qualified"
    assert cost == pytest.approx(0.05)
    reject = {c["model"]: c.get("rejected") for c in considered}
    assert reject["m-low"] == "context_below_min"


def test_reasoning_floor_excludes_model(fr, monkeypatch):
    bench = _bench()
    bench["models"]["m-cheap"]["reasoning"] = "basic"
    cfg = _cfg()
    monkeypatch.setattr(fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))
    def fake_select(model, **kwargs):
        cost = {"m-good": 0.10, "m-cheap": 0.05, "m-low": 0.01}[model]
        return [fr.ProviderCandidate(name=model, model=model, effective_cost=cost,
                                     dispatch_fn=lambda *a: True, reason="test")]
    monkeypatch.setattr(fr, "select_provider", fake_select)
    model, _reason, _cost, considered = fr._tier_resolve_uncached("tier/compression-test")
    assert model == "m-good"
    assert {c["model"]: c.get("rejected") for c in considered}["m-cheap"] == "reasoning_below_min"


def test_cost_ceiling_excludes_expensive_model(fr, monkeypatch):
    _setup(fr, monkeypatch, {"m-good": 0.10, "m-cheap": 0.50, "m-low": 0.01})
    model, _reason, _cost, considered = fr._tier_resolve_uncached("tier/compression-test")
    assert model == "m-good"
    assert {c["model"]: c.get("rejected") for c in considered}["m-cheap"] == "cost_above_max"


def test_fail_closed_when_no_candidate_qualifies(fr, monkeypatch):
    _setup(fr, monkeypatch, {"m-good": 0.99, "m-cheap": 0.99, "m-low": 0.99})
    model, reason, _cost, _considered = fr._tier_resolve_uncached("tier/compression-test")
    assert model == ""
    assert reason == "empty_pool_fail_closed"


def test_unknown_benchmark_is_excluded(fr, monkeypatch):
    cfg = _cfg()
    cfg["tiers"]["tier/compression-test"]["candidates"].append("m-unknown")
    bench = _bench()
    monkeypatch.setattr(fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))
    def fake_select(model, **kwargs):
        return [fr.ProviderCandidate(name=model, model=model, effective_cost=0.01,
                                     dispatch_fn=lambda *a: True, reason="test")]
    monkeypatch.setattr(fr, "select_provider", fake_select)
    _model, _reason, _cost, considered = fr._tier_resolve_uncached("tier/compression-test")
    assert {c["model"]: c.get("rejected") for c in considered}["m-unknown"] == "no_benchmark_entry"


def test_live_aux_tier_config_is_valid_bool():
    import yaml
    tiers = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())["tiers"]
    for name in ("tier/compression-1m", "tier/aux-judge"):
        t = tiers[name]
        assert t["fallback_policy"] == "fail_closed"
        assert t["resolution"] == "cheapest"
        assert t["candidates"]
        assert t.get("max_cost_per_m") is not None
