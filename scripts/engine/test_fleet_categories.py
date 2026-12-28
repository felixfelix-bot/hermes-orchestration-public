#!/usr/bin/env python3
"""Five manually selectable Fleet benchmark categories (tier/fleet-1..5)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "engine" / "flat_router.py"


def _load_fr():
    spec = importlib.util.spec_from_file_location("flat_router_fleet_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _tiers():
    return yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())["tiers"]


def test_five_categories_exist_fail_closed_and_monotonic():
    tiers = _tiers()
    names = [f"tier/fleet-{i}" for i in range(1, 6)]
    for n in names:
        assert n in tiers, n
        assert tiers[n]["fallback_policy"] == "fail_closed"
        assert tiers[n]["candidates"]
    floors = [tiers[n] for n in names]
    assert floors[0]["min_coding_class"] == "economy"
    assert floors[1]["min_coding_class"] == "solid"
    assert floors[2]["min_coding_class"] == "pro"
    assert floors[2]["min_reasoning"] == "solid"
    assert floors[3]["min_benchmark_score"] == 55
    assert floors[4]["resolution"] == "listed"


def test_all_fleet_candidates_are_declared_routable():
    fr = _load_fr()
    tiers = _tiers()
    for i in range(1, 6):
        for m in tiers[f"tier/fleet-{i}"]["candidates"]:
            assert fr.is_model_routable(m), (i, m)


def test_benchmark_score_floor_excludes_missing_and_below():
    fr = _load_fr()
    tier = _tiers()["tier/fleet-4"]
    bench = {"models": {
        "kimi-k3.1": {"context_window": 1048576, "coding_class": "solid",
                      "tool_use": "good", "reasoning": "solid",
                      "benchmark_score": 60.28},
        "deepseek/deepseek-flash": {"context_window": 1048576, "coding_class": "pro",
                                    "tool_use": "strong", "reasoning": "solid",
                                    "benchmark_score": 48.5},
        "deepseek/deepseek-v4.1-flash-1214": {"context_window": 1048576,
                                             "coding_class": "pro",
                                             "tool_use": "strong",
                                             "reasoning": "solid"},
    }}
    assert fr._model_passes_benchmarks("kimi-k3.1", tier, bench) is None
    assert fr._model_passes_benchmarks("deepseek/deepseek-flash", tier, bench) == "benchmark_score_below_min"
    assert fr._model_passes_benchmarks("deepseek/deepseek-v4.1-flash-1214", tier, bench) == "benchmark_score_missing"


def test_fleet_4_resolver_picks_measured_model(fr=None, monkeypatch=None):
    import pytest
    fr = _load_fr()
    cfg = {"tiers": _tiers(), "empty_rate_window_hours": 6,
           "empty_rate_min_samples": 50}
    bench = yaml.safe_load((ROOT / "state/fleet/model_benchmarks.yaml").read_text())
    # use direct function with monkeypatched globals if pytest available
    try:
        mp = pytest.MonkeyPatch()
    except Exception:
        return
    try:
        mp.setattr(fr, "_tier_registry", lambda: (cfg, bench))
        mp.setattr(fr, "_tier_killswitch_active", lambda: False)
        mp.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))
        def fake_select(model, **kwargs):
            cost = {"kimi-k3.1": 0.30, "deepseek/deepseek-flash": 0.05,
                    "deepseek/deepseek-v4.1-flash-1214": 0.05}.get(model, 0.10)
            return [fr.ProviderCandidate(name=model, model=model,
                                         effective_cost=cost,
                                         dispatch_fn=lambda *a: True,
                                         reason="test")]
        mp.setattr(fr, "select_provider", fake_select)
        got, reason, _cost, _c = fr._tier_resolve_uncached("tier/fleet-4")
        assert got == "kimi-k3.1", (got, reason)
        assert reason == "cheapest_qualified"
        got5, reason5, _cost5, _c5 = fr._tier_resolve_uncached("tier/fleet-5")
        assert got5 == "gpt-6.1-sol" and reason5 == "listed_priority"
    finally:
        mp.undo()


def test_opencode_catalog_exposes_five_categories():
    import json
    import subprocess
    doc = json.loads((ROOT / "state/opencode/opencode.json").read_text())
    models = doc["provider"]["zaiproxy"]["models"]
    for i in range(1, 6):
        assert f"tier/fleet-{i}" in models
    tpl = (ROOT / "roles/89-router-peer-client/templates/opencode.json.j2").read_text()
    for i in range(1, 6):
        assert f"tier/fleet-{i}" in tpl
