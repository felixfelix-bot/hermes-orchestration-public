#!/usr/bin/env python3
"""Quality/cost model selection: better AND cheaper only; manager latency guard."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "model_selection_under_test", HERE / "src" / "model_selection.py")
ms = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ms
SPEC.loader.exec_module(ms)
Choice = ms.Choice
select = ms.select_quality_cost


def _c(name, cost, score, latency=None, samples=0):
    return Choice(name, cost, score, latency, samples)


def test_better_and_cheaper_replaces_listed_incumbent():
    d = select([_c("deepseek", 0.20, 48.5), _c("kimi", 0.10, 60.0)])
    assert d.choice.model == "kimi"
    assert d.reason == "better_cheaper"


def test_better_at_equal_cost_replaces_listed_incumbent():
    d = select([_c("deepseek", 0.10, 48.5), _c("kimi", 0.10, 60.0)])
    assert d.choice.model == "kimi"


def test_better_but_more_expensive_is_not_an_automatic_upgrade():
    d = select([_c("deepseek", 0.10, 48.5), _c("kimi", 0.50, 60.0)])
    assert d.choice.model == "deepseek"
    assert d.reason == "listed_priority"


def test_equal_quality_cheaper_replaces():
    d = select([_c("deepseek", 0.20, 50.0), _c("kimi", 0.10, 50.0)])
    assert d.choice.model == "kimi"


def test_lower_quality_cheaper_does_not_replace():
    d = select([_c("deepseek", 0.20, 50.0), _c("kimi", 0.01, 40.0)])
    assert d.choice.model == "deepseek"


def test_unknown_quality_cannot_invent_an_upgrade():
    d = select([_c("deepseek", 0.20, 50.0), _c("newmodel", 0.01, None)])
    assert d.choice.model == "deepseek"


def test_manager_latency_budget_rejects_slow_winner():
    d = select(
        [_c("fast", 0.20, 50.0, latency=1000, samples=10),
         _c("slow-better", 0.10, 60.0, latency=200000, samples=10)],
        latency_sensitive=True,
        max_latency_ms_per_1k_output=60000,
        latency_min_samples=5,
    )
    assert d.choice.model == "fast"
    assert d.reason == "latency_budget"


def test_async_tier_keeps_slow_better_cheaper_model():
    d = select(
        [_c("fast", 0.20, 50.0, latency=1000, samples=10),
         _c("slow-better", 0.10, 60.0, latency=200000, samples=10)],
        latency_sensitive=False,
    )
    assert d.choice.model == "slow-better"
    assert d.reason == "better_cheaper"


def test_latency_thin_data_fails_open():
    d = select(
        [_c("incumbent", 0.20, 50.0, latency=1000, samples=10),
         _c("new-better", 0.10, 60.0, latency=999999, samples=2)],
        latency_sensitive=True,
        max_latency_ms_per_1k_output=60000,
        latency_min_samples=5,
    )
    assert d.choice.model == "new-better"


def test_no_latency_budget_keeps_better_cheaper():
    d = select(
        [_c("fast", 0.20, 50.0, latency=1000, samples=10),
         _c("slow-better", 0.10, 60.0, latency=99999, samples=10)],
        latency_sensitive=True,
    )
    assert d.choice.model == "slow-better"


def test_median_latency_per_1k_output():
    assert ms.median_latency_per_1k_output([(1000, 100), (3000, 100)]) == (20000.0, 2)
    assert ms.median_latency_per_1k_output([(1000, 0)]) == (None, 0)


# ── tier/config integration contracts (RED until the registry is updated) ──
ROOT = HERE.parents[1]


def _tiers():
    import yaml
    return yaml.safe_load(
        (ROOT / "state" / "fleet" / "model_tiers.yaml").read_text())["tiers"]


def test_manager_uses_fleet3_benchmark_floor_and_legacy_alias_mirrors_it():
    tiers = _tiers()
    tier = tiers["tier/fleet-3"]
    assert tier["resolution"] == "cheapest"
    assert tier["min_coding_class"] == "pro"
    assert tier["min_tool_use"] == "strong"
    assert tier["min_reasoning"] == "solid"
    assert tier["fallback_policy"] == "fail_closed"
    legacy = tiers["tier/manager-min"]
    assert legacy.get("deprecated") is True
    assert legacy.get("alias_of") == "tier/fleet-3"
    for key in ("resolution", "min_context", "min_coding_class",
                "min_tool_use", "max_empty_rate", "min_reasoning",
                "fallback_policy", "candidates", "fallback_model"):
        assert legacy[key] == tier[key], key


def test_async_work_tiers_stay_latency_insensitive():
    tiers = _tiers()
    for name in ("tier/delegation", "tier/coding-worker",
                 "tier/worker-heavy", "tier/consultant"):
        assert tiers[name].get("latency_sensitive", False) is False, name
        assert tiers[name]["resolution"] == "quality_cost", name
        assert "kimi-k3.1-pro" in tiers[name]["candidates"], name


def test_review_tiers_keep_ordered_family_policy():
    tiers = _tiers()
    for name in ("tier/review-glm", "tier/review-kimi"):
        assert tiers[name].get("resolution", "listed") != "quality_cost", name


def _load_flat_router():
    import importlib.util
    import sys
    saved = sys.modules.get("flat_router")
    for p in (str(HERE), str(HERE / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("flat_router", HERE / "flat_router.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["flat_router"] = mod
    spec.loader.exec_module(mod)
    return mod, saved


@pytest.fixture(scope="module")
def fr():
    mod, saved = _load_flat_router()
    yield mod
    if saved is None:
        import sys
        sys.modules.pop("flat_router", None)
    else:
        import sys
        sys.modules["flat_router"] = saved


@pytest.mark.parametrize(("kimi_cost", "expected"), [
    (0.10, "kimi-k3.1-pro"),
    (0.50, "hermes/workhorse"),
])
def test_resolver_actually_uses_quality_cost_mode(fr, monkeypatch, kimi_cost, expected):
    cfg = {"tiers": {"tier/test": {
        "resolution": "quality_cost",
        "min_context": 1000, "min_coding_class": "solid",
        "min_tool_use": "good", "max_empty_rate": 0.01,
        "latency_sensitive": False, "latency_min_samples": 5,
        "candidates": ["hermes/workhorse", "kimi-k3.1-pro"],
        "fallback_model": "hermes/workhorse",
    }}, "empty_rate_window_hours": 6, "empty_rate_min_samples": 50}
    bench = {"models": {
        "hermes/workhorse": {"context_window": 10000, "coding_class": "pro",
                             "tool_use": "strong", "benchmark_score": 48.5},
        "kimi-k3.1-pro": {"context_window": 10000, "coding_class": "pro",
                          "tool_use": "strong", "benchmark_score": 60.28},
    }}
    monkeypatch.setattr(fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))
    monkeypatch.setattr(fr, "_model_latency_stats", lambda *a: (None, 0))
    costs = {"hermes/workhorse": 0.20, "kimi-k3.1-pro": kimi_cost}

    def fake_select(model, **kwargs):
        cost = costs[model]
        return [fr.ProviderCandidate(model=model, name=model, effective_cost=cost,
                                     dispatch_fn=lambda *a: True, reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)
    got, reason, cost, _ = fr._tier_resolve_uncached("tier/test")
    assert got == expected
    assert reason == ("better_cheaper" if expected.startswith("kimi") else "listed_priority")


def test_model_latency_stats_uses_recent_successful_completion_samples(
        fr, monkeypatch, tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "zai_usage.db")
    conn.execute(
        "CREATE TABLE api_calls (ts REAL, model TEXT, status_code INTEGER, "
        "duration_ms INTEGER, completion_tokens INTEGER, finish_reason TEXT)")
    conn.executemany(
        "INSERT INTO api_calls (ts,model,status_code,duration_ms,completion_tokens) "
        "VALUES (?,?,?,?,?)",
        [(1e12, "kimi-k3.1-pro", 200, 1000, 100),
         (1e12, "kimi-k3.1-pro", 200, 3000, 100),
         (1e12, "kimi-k3.1-pro", 200, 9000, 0),
         (1e12, "kimi-k3.1-pro", 500, 9000, 100)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_MODEL_LATENCY_CACHE", {"ts": 0.0, "values": {}})
    latency, samples = fr._model_latency_stats(
        "kimi-k3.1-pro", {"models": {"kimi-k3.1-pro": {}}})
    assert samples == 2
    assert latency == pytest.approx(20000.0)


def test_manager_latency_budget_applies_at_resolver(fr, monkeypatch):
    cfg = {"tiers": {"tier/manager-test": {
        "resolution": "quality_cost",
        "min_context": 1000, "min_coding_class": "solid",
        "min_tool_use": "good", "max_empty_rate": 0.01,
        "latency_sensitive": True, "max_latency_ms_per_1k_output": 60000,
        "latency_min_samples": 5,
        "candidates": ["fast", "slow-better"],
        "fallback_model": "fast",
    }}, "empty_rate_window_hours": 6, "empty_rate_min_samples": 50}
    bench = {"models": {
        "fast": {"context_window": 10000, "coding_class": "solid",
                 "tool_use": "good", "benchmark_score": 50},
        "slow-better": {"context_window": 10000, "coding_class": "pro",
                        "tool_use": "strong", "benchmark_score": 60},
    }}
    latency = {"fast": (1000.0, 10), "slow-better": (200000.0, 10)}
    monkeypatch.setattr(fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))
    monkeypatch.setattr(fr, "_model_latency_stats",
                        lambda m, *a, **k: latency[m])
    costs = {"fast": 0.20, "slow-better": 0.10}

    def fake_select(model, **kwargs):
        return [fr.ProviderCandidate(model=model, name=model,
                                     effective_cost=costs[model],
                                     dispatch_fn=lambda *a: True, reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)
    got, reason, _, _ = fr._tier_resolve_uncached("tier/manager-test")
    assert got == "fast"
    assert reason == "latency_budget"


def test_quality_selection_kill_switch_restores_listed_order(fr, monkeypatch, tmp_path):
    (tmp_path / ".disable_quality_selection").touch()
    cfg = {"tiers": {"tier/test": {
        "resolution": "quality_cost",
        "min_context": 1000, "min_coding_class": "solid",
        "min_tool_use": "good", "max_empty_rate": 0.01,
        "latency_sensitive": False,
        "candidates": ["incumbent", "better-cheaper"],
        "fallback_model": "incumbent",
    }}, "empty_rate_window_hours": 6, "empty_rate_min_samples": 50}
    bench = {"models": {
        "incumbent": {"context_window": 10000, "coding_class": "solid",
                      "tool_use": "good", "benchmark_score": 50},
        "better-cheaper": {"context_window": 10000, "coding_class": "pro",
                           "tool_use": "strong", "benchmark_score": 60},
    }}
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a: (0.0, 0))
    monkeypatch.setattr(fr, "_model_latency_stats", lambda *a: (None, 0))

    def fake_select(model, **kwargs):
        return [fr.ProviderCandidate(model=model, name=model,
                                     effective_cost=0.10,
                                     dispatch_fn=lambda *a: True, reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)
    got, reason, _, _ = fr._tier_resolve_uncached("tier/test")
    assert got == "incumbent"
    assert reason == "listed_priority"


def test_quality_module_loads_from_router_tree_not_path(fr):
    mod = fr._load_quality_selection()
    assert Path(mod.__file__).resolve() == (HERE / "src" / "model_selection.py").resolve()


def test_sticky_session_yields_on_policy_upgrade_or_latency_downgrade(fr):
    # Better+cheaper challenger must not be blocked by the cost hysteresis.
    assert fr._should_keep_sticky(
        "incumbent", "better", "better_cheaper", 0.10, 0.10, 0.75) is False
    # Hard manager latency budget failure must switch even when incumbent is cheap.
    assert fr._should_keep_sticky(
        "slow", "fast", "latency_budget", 0.10, 0.01, 0.75) is False
    # Ordinary sticky behavior remains: challenger must be 25% cheaper.
    assert fr._should_keep_sticky(
        "incumbent", "other", "cheapest_qualified", 0.09, 0.10, 0.75) is True
    assert fr._should_keep_sticky(
        "incumbent", "other", "cheapest_qualified", 0.07, 0.10, 0.75) is False





