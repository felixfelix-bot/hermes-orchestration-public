#!/usr/bin/env python3
"""Numes direct Routstr lane: exact model identity + market-price wiring.

Why: adding an inexpensive OpenAI-compatible endpoint is not enough. It must be
registered in every registry used by the flat market, use the same single-lane
external dispatcher as the other providers, and yield if its live price rises.

Run: python3 -m pytest scripts/engine/test_numes_lane.py -q
"""
from __future__ import annotations

import importlib.util
import io
import json
import math
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
LANE = "numes"
EXACT_MODELS = {"kimi-k3.1-pro", "kimi-k3", "glm-5.3-flash"}


@pytest.fixture(scope="module")
def engine():
    """Load this worktree's engine, avoiding installed/deployed module copies."""
    saved = {name: sys.modules.get(name) for name in ("zai_proxy", "flat_router")}
    mods = {}
    for name in saved:
        for p in (str(HERE), str(HERE / "src")):
            if p not in sys.path:
                sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        for p in (str(HERE), str(HERE / "src")):
            if p in sys.path:
                sys.path.remove(p)
                sys.path.insert(0, p)
        mods[name] = mod
    yield types.SimpleNamespace(zp=mods["zai_proxy"], fr=mods["flat_router"])
    for name, old in saved.items():
        if old is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = old


def test_provider_declares_exact_models_only(engine):
    assert LANE in engine.fr.PROVIDER_MODELS
    assert engine.fr.PROVIDER_MODELS[LANE] == EXACT_MODELS
    assert "deepseek/deepseek-flash" not in engine.fr.PROVIDER_MODELS[LANE]
    assert "hermes/workhorse" not in engine.fr.PROVIDER_MODELS[LANE]


@pytest.mark.parametrize("model", sorted(EXACT_MODELS))
def test_translation_is_verbatim_per_exact_model(engine, model):
    assert engine.zp._PROVIDER_MODEL_NAMES[LANE][model] == model
    assert engine.fr._resolve_model_for_provider(LANE, model) == model


def test_endpoint_has_single_v1_path(engine):
    endpoint = engine.zp.EXTERNAL_PROVIDERS[LANE]
    assert endpoint["base_url"] == "https://numes.chatstr.ai/v1"


def test_credentials_are_loaded_and_required(engine, monkeypatch):
    monkeypatch.setenv("NUMES_API_KEY", "test-key-not-a-real-secret")
    monkeypatch.setenv("NUMES_BASE", "https://numes.test.invalid")
    keys = engine.zp._load_external_keys()
    assert keys["numes"] == "test-key-not-a-real-secret"
    assert keys["numes_base"] == "https://numes.test.invalid"
    assert LANE in engine.zp._KEYED_LANES
    monkeypatch.setattr(engine.zp, "_EXTERNAL_KEYS", {"numes": ""})
    assert engine.zp._lane_has_key(LANE) is False
    monkeypatch.setattr(engine.zp, "_EXTERNAL_KEYS", {"numes": "configured"})
    assert engine.zp._lane_has_key(LANE) is True


def test_external_dispatch_contacts_only_numes(engine):
    calls = []
    handler = types.SimpleNamespace(
        _try_external_single=lambda name, body, model, buf, t0: calls.append(name) or True)
    assert engine.fr._dispatch_to_provider(
        handler, LANE, b"{}", "kimi-k3.1-pro", bytearray(), 0.0) is True
    assert calls == [LANE]


def test_positive_per_token_seed_and_tier(engine):
    assert engine.fr.PROVIDER_TIER[LANE] == "per_token"
    assert engine.fr._SEED_RATES[LANE] > 0


def test_numes_joins_shadow_market_registry(engine):
    optimizer = getattr(engine.zp, "_shadow_optimizer", None)
    if optimizer is None:
        pytest.skip("optional numpy-backed shadow registry unavailable")
    provider = optimizer._providers[LANE]
    assert provider["price_kalman"].predict() >= 0.001
    assert "consumption_kalman" in provider


def test_live_catalog_rate_preserves_zero_and_nonzero(monkeypatch, engine):
    """Free-token rows mean 0.0; missing/unknown rates do not look free."""
    monkeypatch.setattr(
        engine.zp, "_fetch_openrouter_style_rates",
        lambda base, cache: cache.update(
            ts=1.0, rates={"kimi-k3.1-pro": 0.0, "kimi-k3": 1.2}) or dict(cache))
    monkeypatch.setattr(engine.zp, "_numes_rates_cache",
                       {"rates": None, "ts": 0.0}, raising=False)
    assert engine.zp._get_numes_rate("kimi-k3") == pytest.approx(1.2)
    assert engine.zp._get_numes_rate("kimi-k3.1-pro") == pytest.approx(0.0)
    assert engine.zp._get_numes_rate("not-served") is None


@pytest.mark.parametrize(("catalog_rate", "expected"), [
    (0.0, 0.001),         # floored, not an unmeasured zero-price claim
    (3.0, 3.0),           # price drift must reroute around the lane
])
def test_market_price_uses_live_model_rate(
        monkeypatch, engine, catalog_rate, expected):
    monkeypatch.setattr(engine.zp, "_get_numes_rate", lambda model: catalog_rate)
    monkeypatch.setattr(engine.fr, "_is_provider_healthy", lambda name: True)
    monkeypatch.setattr(engine.zp, "_shadow_optimizer", None)
    monkeypatch.setitem(engine.fr._SEED_RATES, LANE, 999.0)
    got = engine.fr._get_effective_cost(LANE, "kimi-k3.1-pro")
    assert got == pytest.approx(expected)


@pytest.mark.parametrize("lowest", [True, False])
def test_market_winner_changes_with_price(monkeypatch, engine, lowest):
    monkeypatch.setattr(engine.fr, "PROVIDER_MODELS", {
        LANE: {"kimi-k3"}, "paid": {"kimi-k3"}})
    monkeypatch.setattr(engine.fr, "_passes_live_catalog_guard", lambda *a: True)
    monkeypatch.setattr(engine.fr, "_lane_has_key", lambda *a: True)
    monkeypatch.setattr(engine.fr, "_get_effective_cost", lambda name, *a, **kw: (
        0.001 if name == LANE and lowest else 1.0 if name == LANE else 0.5))
    selected = [c.name for c in engine.fr.select_provider("kimi-k3")]
    assert selected[0] == (LANE if lowest else "paid")


def test_unhealthy_lane_is_priced_out_not_selected(monkeypatch, engine):
    monkeypatch.setattr(engine.fr, "_is_provider_healthy", lambda name: name != LANE)
    monkeypatch.setattr(engine.zp, "_get_numes_rate", lambda model: 0.0)
    assert math.isinf(engine.fr._get_effective_cost(LANE, "kimi-k3"))


def _load_cost_extractor():
    """Load by path, immune to sys.path changes made by other engine tests."""
    spec = importlib.util.spec_from_file_location(
        "numes_cost_extraction_under_test", HERE / "src" / "cost_extraction.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_nested_msat_usage_cost_is_converted(monkeypatch):
    extract_cost = _load_cost_extractor().extract_cost

    monkeypatch.setenv("BTC_USD_RATE", "80000")
    response = json.dumps({"usage": {
        "total_tokens": 100,
        "cost": {"charged_msats": 1250, "total_msats": 1250},
    }}).encode()
    usd, source = extract_cost(LANE, response)
    assert usd == pytest.approx(0.001)
    assert source == "measured"


def test_zero_charge_and_streaming_cost_are_preserved(monkeypatch):
    extract_cost = _load_cost_extractor().extract_cost

    monkeypatch.setenv("BTC_USD_RATE", "80000")
    response = b'data: {"usage":{"cost":{"charged_msats":0,"total_msats":0}}}\n\n'
    assert extract_cost(LANE, response) == (0.0, "measured")


def test_numes_balance_and_dryness_gate(monkeypatch, engine):
    monkeypatch.setattr(engine.zp, "_numes_balance_cache",
                       {"entry": None, "ts": 0.0}, raising=False)
    response = io.StringIO(json.dumps({"balance": 1000, "total_spent": 0}))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: response)
    balance = engine.zp._numes_balance_snapshot()
    assert balance["remaining_msats"] == 1000
    monkeypatch.setattr(engine.zp, "_numes_balance_snapshot",
                       lambda: {"remaining_msats": 0, "used_pct": 100})
    assert engine.fr._is_provider_funded(LANE) is False


@pytest.mark.parametrize("probe_path", (
    "scripts/fleet/provider_probe.py",
    "state/manager/scripts/provider_probe.py",
))
def test_reasoning_probe_has_real_generation_budget(probe_path):
    spec = importlib.util.spec_from_file_location(
        "numes_probe_budget", ROOT / probe_path)
    pp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pp)
    pp.ENV = {"NUMES_API_KEY": "test-key"}
    calls = []

    def req(url, key, method="GET", body=None, timeout=None):
        calls.append((url, method, body, timeout))
        return 200, 10.0, ""

    pp._req = req
    msg = pp.probe_one(LANE, True)
    assert msg["ok"] is True
    deep_body, deep_timeout = calls[-1][2], calls[-1][3]
    assert deep_body["max_tokens"] >= 256
    assert deep_timeout >= 60.0


@pytest.mark.parametrize("probe_path", (
    "scripts/fleet/provider_probe.py",
    "state/manager/scripts/provider_probe.py",
))
def test_provider_probe_uses_exact_kimi_model(probe_path):
    spec = importlib.util.spec_from_file_location(
        "numes_provider_probe", ROOT / probe_path)
    provider_probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(provider_probe)

    base, env_names, model = provider_probe.PROVIDERS[LANE]
    assert base == "https://numes.chatstr.ai/v1"
    assert env_names == ["NUMES_API_KEY"]
    assert model == "kimi-k3.1-pro"


def test_secret_classification_and_consumers():
    policy = json.loads((ROOT / "config" / "policy" / "secrets.json").read_text())
    assert "NUMES_BASE" in policy["config_name_patterns"]
    assert "NUMES_*" in policy["consumers"]["router-leaseholder"]
    # refs.json and env.enc.yaml are regenerated atomically by secret_refs.py
    # on the vault/operator node, never hand-authored as a fake encrypted set.


def test_capacity_and_derived_configs():
    capacity = json.loads((ROOT / "state" / "fleet" / "lane_capacity.json").read_text())
    assert capacity["lanes"][LANE]["kind"] == "paygo"
    raw = (ROOT / "scripts" / "governance" / "derive_lane_model_coverage.py").read_text()
    assert '"numes": ["numes"]' in raw
    coverage = json.loads((ROOT / "state" / "fleet" / "lane_model_coverage.json").read_text())
    assert set(coverage["lanes"][LANE]["models"]) == EXACT_MODELS


def test_kimi_is_advertised_with_numes_pool(engine):
    advertised = {m[0] for m in engine.zp.ADVERTISED_MODELS}
    assert "kimi-k3.1-pro" in advertised
    assert engine.zp.MODEL_POOL["kimi-k3.1-pro"] == LANE


def test_kimi_context_registry_entry():
    registry = json.loads(
        (ROOT / "config" / "desired" / "router" / "model_context_registry.json")
        .read_text())
    assert registry["kimi-k3.1-pro"] == 1048576



def test_opencode_config_uses_safe_output_caps():
    config = json.loads((ROOT / "state" / "opencode" / "opencode.json").read_text())
    provider = config["providers"][LANE]
    assert provider["settings"]["baseURL"] == "https://numes.chatstr.ai/v1"
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert set(provider["models"]) == {"kimi-k3.1-pro", "glm-5.3-flash"}
    for model in provider["models"].values():
        assert model["limit"]["output"] == 65536
    api_key = provider["settings"]["apiKey"]
    assert api_key.startswith("{file:") and "secrets/" in api_key
    assert "sk-" not in json.dumps(provider)


def test_last_resort_never_dials_an_explicitly_disabled_lane(monkeypatch, engine):
    cands = [engine.fr.ProviderCandidate(
        name=n, model="kimi-k3.1-pro", effective_cost=float("inf"),
        dispatch_fn=lambda *args, **kwargs: True, reason="test")
        for n in ("routstrd", LANE)]
    monkeypatch.setattr(engine.fr, "_is_key_healthy", lambda n: True)
    monkeypatch.setattr(engine.fr, "_is_provider_funded", lambda n: True)
    monkeypatch.setattr(engine.fr, "_is_manually_disabled", lambda n: n == LANE)
    monkeypatch.setattr(engine.fr, "_lane_has_key", lambda n: True)
    picked = engine.zp._last_resort_candidates(cands)
    assert picked == ["routstrd"]
    only_disabled = engine.zp._last_resort_candidates([c for c in cands if c.name == LANE])
    assert only_disabled == []


def test_numes_cost_estimate_uses_the_exact_model_rate(monkeypatch, engine):
    monkeypatch.setattr(engine.zp, "_get_numes_rate", lambda model: 0.002)
    got = engine.zp._estimate_cost_usd(LANE, 1_000_000, model="kimi-k3")
    assert got == pytest.approx(0.002)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
