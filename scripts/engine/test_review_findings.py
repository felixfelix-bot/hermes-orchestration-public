#!/usr/bin/env python3
"""Regression tests for the cold cross-family review findings (2026-11-08)."""
from __future__ import annotations

import io
import importlib.util
import json
import math
import sys
import time
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


@pytest.fixture(scope="module")
def engine():
    saved = {}
    names = ("zai_proxy", "flat_router")
    paths = []
    for p in (str(HERE), str(HERE / "src")):
        if p not in paths:
            paths.append(p)
    sys.path[:0] = paths
    for name in names:
        saved[name] = sys.modules.get(name)
        spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    yield types.SimpleNamespace(zp=sys.modules[names[0]], fr=sys.modules[names[1]])
    for name, old in saved.items():
        if old is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old


def _candidates(fr, model, cost=0.1):
    return [fr.ProviderCandidate(
        name="candidate", model=model, effective_cost=cost,
        dispatch_fn=lambda *a: True, reason="test")]


def test_stale_positive_funding_expires_and_reserved_money_is_not_available(engine, monkeypatch):
    entry = {"remaining_msats": 1000, "reserved_msats": 0, "used_pct": 0}
    monkeypatch.setattr(engine.zp, "_numes_balance_cache", {"entry": entry, "ts": time.time() - 900})
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError()))
    # Stale positive cache must not keep a dry wallet alive.
    assert engine.zp._numes_balance_snapshot()["remaining_msats"] == 0
    # A recent positive balance remains useful during one failed probe, but a
    # 100%-reserved balance is not spendable even with the cache available.
    entry["reserved_msats"] = 1000
    assert engine.fr._is_provider_funded("numes") is False


def test_funding_fetch_preserves_fresh_grace_but_not_stale(engine, monkeypatch):
    now = time.time()
    entry = {"remaining_msats": 1000, "reserved_msats": 0, "used_pct": 0}
    monkeypatch.setattr(engine.zp, "_numes_balance_cache",
                       {"entry": entry, "ts": now - 200})
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError()))
    assert engine.zp._numes_balance_snapshot()["remaining_msats"] == 1000


def test_quality_helper_failure_does_not_turn_valid_pool_into_empty_fallback(
        engine, monkeypatch):
    cfg = {"tiers": {"tier/test": {
        "resolution": "quality_cost",
        "min_context": 1000, "min_coding_class": "solid",
        "min_tool_use": "good", "max_empty_rate": 0.01,
        "candidates": ["incumbent", "better"], "fallback_model": "incumbent"}},
        "empty_rate_window_hours": 6, "empty_rate_min_samples": 50}
    bench = {"models": {
        "incumbent": {"context_window": 10000, "coding_class": "solid",
                      "tool_use": "good", "benchmark_score": 40},
        "better": {"context_window": 10000, "coding_class": "pro",
                   "tool_use": "strong", "benchmark_score": 60},
    }}
    monkeypatch.setattr(engine.fr, "_tier_registry", lambda: (cfg, bench))
    monkeypatch.setattr(engine.fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(engine.fr, "_model_empty_rate", lambda *args: (0.0, 0))
    monkeypatch.setattr(engine.fr, "_model_latency_stats", lambda *args: (None, 0))
    monkeypatch.setattr(engine.fr, "select_provider",
                        lambda model, **kwargs: _candidates(engine.fr, model))
    monkeypatch.setattr(engine.fr, "_load_quality_selection",
                        lambda: (_ for _ in ()).throw(ImportError("no chooser")))
    got, reason, cost, considered = engine.fr._tier_resolve_uncached("tier/test")
    assert got == "incumbent", (got, reason)
    assert reason == "quality_selection_error"
    assert cost == pytest.approx(0.1)


def test_latency_is_provider_scoped_not_cross_lane(monkeypatch, engine, tmp_path):
    import sqlite3
    conn = sqlite3.connect(tmp_path / "zai_usage.db")
    conn.execute(
        "CREATE TABLE api_calls (ts REAL, key_name TEXT, model TEXT, "
        "status_code INTEGER, duration_ms INTEGER, completion_tokens INTEGER, "
        "finish_reason TEXT)")
    conn.executemany("INSERT INTO api_calls VALUES (?,?,?,?,?,?,?)", [
        (1e12, "numes", "kimi-k3.1-pro", 200, 1000, 100, "stop"),
        (1e12, "numes", "kimi-k3.1-pro", 200, 3000, 100, "stop"),
        (1e12, "numes", "kimi-k3.1-pro", 200, 99000, 100, "length"),
        (1e12, "other", "kimi-k3.1-pro", 200, 999000, 100, "stop"),
    ])
    conn.commit()
    conn.close()
    monkeypatch.setattr(engine.fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(engine.fr, "_MODEL_LATENCY_CACHE", {"ts": 0.0, "values": {}})
    latency, samples = engine.fr._model_latency_stats(
        "kimi-k3.1-pro", {"models": {"kimi-k3.1-pro": {}}}, lane="numes")
    assert samples == 2
    assert latency == pytest.approx(20000.0)


def test_kimi_score_is_exact():
    import yaml
    bench = yaml.safe_load((ROOT / "state" / "fleet" / "model_benchmarks.yaml").read_text())
    assert bench["models"]["kimi-k3.1-pro"]["benchmark_score"] == pytest.approx(60.28)
    values = [65.7, 38.1, 51.7, 72.8, 92.7, 31.5, 75.5, 36.5, 77.1, 61.2]
    assert sum(values) / 10 == pytest.approx(60.28)


def _cost_extractor():
    spec = importlib.util.spec_from_file_location(
        "review_cost_extraction", HERE / "src" / "cost_extraction.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.extract_cost


@pytest.mark.parametrize("bad", ["nan", "inf", "-inf", "0", "-3", "junk"])
def test_bad_btc_quote_never_yields_bad_usd(bad, monkeypatch):
    extract_cost = _cost_extractor()

    monkeypatch.setenv("BTC_USD_RATE", bad)
    buf = json.dumps({"usage": {"cost": {"charged_msats": 1000}}}).encode()
    usd, source = extract_cost("numes", buf)
    assert usd == pytest.approx(0.001), (bad, usd)
    assert math.isfinite(usd) and usd >= 0 and source == "measured"


def test_opencode_does_not_claim_permanent_free_cost():
    config = json.loads((ROOT / "state" / "opencode" / "opencode.json").read_text())
    for name, model in config["providers"]["numes"]["models"].items():
        assert "cost" not in model, f"static permanent zero cost on {name}"
