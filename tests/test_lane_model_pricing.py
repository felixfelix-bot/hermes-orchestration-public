#!/usr/bin/env python3
"""Per-(lane, model) pricing: no model may inherit another model's rate.

WHY THESE EXIST. The OpenRouter lane carried four+ models of wildly different
price and priced every one of them from a single provider-level Kalman base. The
2026-11-12 measurement: the lane's own measured rate was $0.0216/M, the vendor
card said $0.135/M, and the candidate the router actually ranked was $2.04/M —
so a cheap model never won a dispatch, and when it did win it was ordered below
lanes that cost real money. Meanwhile kimi-k3.1 (output $8.41/M, the priciest
rung on the lane) would have set the price for everything if the collapse ran the
other way.

The mechanism already existed — ``model_rates.json`` is keyed by
``lanes.<lane>.<model>`` and ``_model_rate_blended`` prefers it — but the
OpenRouter lane had rows for only two DeepSeek ids, so everything else fell back
to the lane-wide Kalman. These tests pin the fix:

  (a) every routable openrouter model resolves its OWN row;
  (b) a row's blended price is derived from that row only — a cheap sibling
      cannot be dragged up by an expensive one;
  (c) kimi-k3.1 is served by the ollama subscription (marginal $0), not by the
      priciest carrier, because the subscription already pays for it;
  (d) rates are priced per million, not per token (the vendor card returns
      per-token floats; a silent unit error is a 1e6 pricing mistake).

Run:  python3 -m pytest tests/test_lane_model_pricing.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"
RATES = ROOT / "state" / "fleet" / "model_rates.json"

sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

spec = importlib.util.spec_from_file_location("fr_pricing", ENGINE / "flat_router.py")
fr = importlib.util.module_from_spec(spec)
sys.modules["fr_pricing"] = fr
spec.loader.exec_module(fr)


# ── the rate table is complete for every routable openrouter model ──────────
def _or_rows() -> dict:
    return json.loads(RATES.read_text())["lanes"]["openrouter"]


def test_every_routable_openrouter_model_has_its_own_row():
    rows = _or_rows()
    missing = [m for m in fr.PROVIDER_MODELS["openrouter"] if m not in rows]
    assert not missing, (
        f"openrouter models with no (lane, model) row fall back to the lane-wide "
        f"Kalman rate: {missing}")


def test_rows_are_positive_and_plausible_per_million():
    for model, row in _or_rows().items():
        assert row["input"] > 0, f"{model}: input must be > 0"
        assert row["output"] > 0, f"{model}: output must be > 0"
        # A per-TOKEN value pasted into a per-MILLION field is 1e6 too small.
        assert row["input"] >= 0.001, f"{model}: input {row['input']} looks like $/token"
        assert row["output"] >= 0.001, f"{model}: output {row['output']} looks like $/token"
        # …and a per-million value scaled twice is absurdly large.
        assert row["output"] < 500, f"{model}: output {row['output']}/M is implausible"


def test_expensive_model_does_not_price_the_whole_lane():
    rows = _or_rows()
    kimi = rows["kimi-k3.1"]
    cheap = rows["glm-5.3-flash"]
    assert kimi["output"] > 10 * cheap["output"], (
        "this test is meaningless unless the lane really spans very different prices")


# ── blended price derives from ONE row ──────────────────────────────────────
def _use_repo_rates(monkeypatch):
    """Point the loader at the repo table.

    ``_MODEL_RATES_PATH`` is resolved at import time, so ``setenv`` alone would
    leave the test reading whatever is deployed in ~/.hermes/bot — which is
    exactly the stale-copy failure these tests exist to catch.
    """
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", RATES)
    fr._MODEL_RATES_CACHE.update({"mtime": 0.0, "data": None})


@pytest.mark.parametrize("model", [
    "deepseek/deepseek-flash", "kimi-k3.1", "tencent/hy4-preview",
    "glm-5.3", "glm-5.3-flash", "deepseek/deepseek-v4-pro",
])
def test_blended_price_comes_from_the_models_own_row(model, monkeypatch):
    _use_repo_rates(monkeypatch)
    rows = _or_rows()
    got = fr._model_rate_blended("openrouter", model)
    row = rows[model]
    cached = row.get("cached_input")
    inp = row["input"]
    if cached is not None:
        h = max(0.0, min(1.0, float(row.get("cache_hit_ratio", 0.91))))
        inp = h * float(cached) + (1.0 - h) * float(inp)
    want = inp * 0.75 + float(row["output"]) * 0.25
    assert got == pytest.approx(want, rel=1e-9)


def test_cheap_model_is_not_dragged_up_by_an_expensive_sibling(monkeypatch):
    _use_repo_rates(monkeypatch)
    cheap = fr._model_rate_blended("openrouter", "glm-5.3-flash")
    dear = fr._model_rate_blended("openrouter", "kimi-k3.1")
    assert cheap < dear / 10, (
        f"glm-5.3-flash ({cheap}) priced close to kimi-k3.1 ({dear}) means the "
        "lane-wide collapse is back")


# ── kimi-k3.1 rides the subscription, not the priciest carrier ──────────────
def test_kimi_k31_is_declared_on_the_ollama_lane():
    assert "kimi-k3.1" in fr.PROVIDER_MODELS["ollama_cloud"], (
        "the ollama subscription serves kimi-k3.1-pro (live 1-token probe 200); "
        "without the rung it can only ship on the doxed, most expensive lane")


def test_kimi_k31_is_on_an_included_lane_so_internal_traffic_pays_nothing():
    lanes = [n for n, ids in fr.PROVIDER_MODELS.items() if "kimi-k3.1" in ids]
    assert lanes, "kimi-k3.1 must be routable on at least one lane"
    included = [n for n in lanes
                if fr.PROVIDER_TIER.get(n) in ("included", "flat")]
    assert included, (
        f"kimi-k3.1 lanes are {lanes}, none of which is a subscription — every "
        "K3.1 call would then be paid at a per-token rate even though the "
        "subscription serves it")


def test_kimi_k31_can_never_carry_sold_traffic():
    """Recorded limitation, not an accident.

    Every lane that serves kimi-k3.1 is doxed (ollama_cloud, openrouter), so a
    SOLD request can never be routed to it. That is correct opsec — it just has
    to be stated, because it also means K3.1 is review/internal-only by
    construction and must never be a tier default for customer traffic.
    """
    lanes = [n for n, ids in fr.PROVIDER_MODELS.items() if "kimi-k3.1" in ids]
    assert lanes and all(n in fr.DOXED_PROVIDERS for n in lanes), (
        f"kimi-k3.1 is served by a non-doxed lane {lanes} — re-check the "
        "sold-traffic policy before shipping it to customers")


def test_subscription_lane_prices_kimi_k31_at_the_sunk_cost_floor(monkeypatch):
    _use_repo_rates(monkeypatch)
    cands = fr.select_provider("kimi-k3.1", caller_class="internal")
    assert cands, "kimi-k3.1 must have a candidate"
    first = cands[0]
    assert first.name == "ollama_cloud", (
        f"cheapest candidate is {first.name}; the subscription lane should win "
        "because its marginal cost is $0")
    assert first.effective_cost < 0.01, (
        f"{first.name} priced at {first.effective_cost}/M — an included "
        "subscription must price at the sunk-cost floor, not at a market rate")


def test_subscription_dispatch_translates_to_the_native_slug(monkeypatch):
    """ollama serves kimi-k3.1 as "kimi-k3.1-pro"; the bare id would 404.

    The candidate carries the CANONICAL id (translation happens at dispatch, in
    zai_proxy's provider-name map), so assert on the map that does the work.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location("zp_kimi", ENGINE / "zai_proxy.py")
    zp = importlib.util.module_from_spec(spec)
    sys.modules["zp_kimi"] = zp
    spec.loader.exec_module(zp)
    assert zp._PROVIDER_MODEL_NAMES["ollama_cloud"].get("kimi-k3.1") == "kimi-k3.1-pro"
    # And the candidate still resolves, at the subscription price.
    _use_repo_rates(monkeypatch)
    cands = fr.select_provider("kimi-k3.1", caller_class="internal")
    oc = [c for c in cands if c.name == "ollama_cloud"]
    assert oc and oc[0].effective_cost < 0.01
