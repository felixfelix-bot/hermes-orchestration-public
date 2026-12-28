#!/usr/bin/env python3
"""OR per-model cache-aware pricing + cache-capable upstream pin (first increment).

Measured live 2026-09-27 (raw: ~/reports/canary/or-deepseek-cache-probe-2026-09-27.json,
writeup: ~/reports/or-cache-pinning-finding-2026-09-27.md):

  model deepseek/deepseek-v4.1-flash, identical ~16,153-token prefix sent twice

  * OpenRouter DEFAULT (its documented price-based load balancing) rotated the
    upstream per request (pass 1 Parasail $0.0048651, pass 2 Novita $0.003162315),
    cached_tokens stayed 0 — a different provider cannot see the previous
    provider's prefix cache, so we pay the FULL input rate every call.
  * PINNED to InferenceNet: pass 2 served 16,128/16,153 tokens from cache at
    $0.001/M → $0.000021643 vs $0.000569995 (~26x cheaper per call).

Two assertions of the first increment, RED before the change:

  (a) an OR dispatch for a cache-eligible model carries an explicit upstream
      preference (`provider.order` of cache-capable upstreams +
      `allow_fallbacks: true`) instead of relying on OR's default rotation;
  (b) the OR lane's per-model effective price for deepseek/deepseek-flash uses a
      cache-aware rate (full $0.077 / cached $0.01 / out $0.55, ~91% measured
      hit), not the provider-level seed. Those are the PINNED upstream's
      published figures as re-read 2026-10-12 (pr/or-rates-fix); the same
      upstream's earlier readings were $0.105 / $0.015 / $0.60 (2026-10-10) and
      $0.035 / $0.001 / $0.29 (2026-09-27) — refreshed here after the vendor
      re-priced (see tests/test_price_truth_audit.py for the drift control).

Run:
  /usr/bin/python3 -m pytest tests/test_or_cache_pin.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"
CONFIG = ROOT / "state" / "fleet" / "or_upstream_order.json"
REPO_RATES = ROOT / "state" / "fleet" / "or_model_rates.json"

sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec)
sys.modules["zp"] = zp
spec.loader.exec_module(zp)

CANONICAL_OR_MODEL = "deepseek/deepseek-v4.1-flash"   # the slug OpenRouter serves
CANONICAL_MODEL_ID = "deepseek/deepseek-flash"        # the fleet's canonical id

# From openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash/endpoints —
# the PINNED upstream's own published card (order[0] = InferenceNet), fetched
# live 2026-10-12 (pr/or-rates-fix): $0.077 in / $0.01 cached_read / $0.55 out.
# Superseded readings of the SAME upstream: $0.105 / $0.015 / $0.60 (2026-10-10)
# and $0.035 / $0.001 / $0.29 (2026-09-27).
FULL_INPUT = 0.077
CACHED_INPUT = 0.01
OUTPUT = 0.55
MEASURED_HIT = 0.91

# The 3:1 input:output blend the engine applies (_BLENDED_RATIO_INPUT/OUTPUT).
CACHE_AWARE_BLENDED = ((CACHED_INPUT * MEASURED_HIT + FULL_INPUT * (1 - MEASURED_HIT))
                       * 0.75 + OUTPUT * 0.25)
UNCACHED_BLENDED = (FULL_INPUT * 0.75 + OUTPUT * 0.25)


@pytest.fixture(autouse=True)
def _repo_rates(monkeypatch):
    """Price from the VERSIONED repo rate table, not the host's live bot copy.

    Mirrors the ``repo_config`` fixture below for ``or_upstream_order.json``:
    the assertions are about the repo's truth, so a host whose deployed
    ``~/.hermes/bot/or_model_rates.json`` lags the repo (pre-deploy) — or is
    simply absent (hermetic CI) — must not decide the test.
    """
    monkeypatch.setattr(zp, "_OR_MODEL_RATES_PATH", str(REPO_RATES))
    zp._or_model_rates_cache.update({"data": None, "ts": 0.0})


@pytest.fixture()
def repo_config(monkeypatch):
    """Point the engine at the repo's versioned config (not the live bot copy)."""
    monkeypatch.setattr(zp, "_OR_UPSTREAM_ORDER_PATH", str(CONFIG))
    monkeypatch.setattr(zp, "_OR_PIN_DISABLE_FLAG",
                        str(CONFIG.parent / "does-not-exist.flag"))
    zp._or_upstream_order_cache.update({"data": None, "ts": 0.0})
    yield CONFIG


@pytest.fixture()
def no_config(monkeypatch, tmp_path):
    """No config file on disk at all (cold/broken node)."""
    monkeypatch.setattr(zp, "_OR_UPSTREAM_ORDER_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setattr(zp, "_OR_PIN_DISABLE_FLAG", str(tmp_path / "absent.flag"))
    zp._or_upstream_order_cache.update({"data": None, "ts": 0.0})


def _body(model: str = CANONICAL_OR_MODEL) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}]}


# ── (b) cache-aware per-model rate ──────────────────────────────────────────

def test_or_rate_entry_declares_a_cached_tier():
    rates = zp._OPENROUTER_MODEL_RATES.get(CANONICAL_OR_MODEL)
    assert rates is not None, "no per-model OR rate entry for the V4.1 Flash slug"
    assert rates["input"] == pytest.approx(FULL_INPUT)
    assert rates["cached_input"] == pytest.approx(CACHED_INPUT)
    assert rates["output"] == pytest.approx(OUTPUT)


def test_or_cached_rate_is_reachable_from_the_canonical_model_id():
    """The hy4 trap: a rate entry with no _MODEL_ID_TO_PROVIDER_ID row is dead code."""
    mapped = zp._MODEL_ID_TO_PROVIDER_ID.get(CANONICAL_MODEL_ID, {}).get("openrouter")
    assert mapped == CANONICAL_OR_MODEL


def test_or_provider_cost_is_cache_aware_and_not_the_provider_seed():
    cost = zp._get_provider_cost("openrouter", CANONICAL_MODEL_ID)
    assert cost == pytest.approx(CACHE_AWARE_BLENDED, abs=1e-6)
    # the cached tier is actually applied: strictly cheaper than paying full
    # input for every prompt token at the same blend
    assert cost < UNCACHED_BLENDED
    # and it is NOT the provider-level openrouter seed
    assert cost != pytest.approx(1.50)


def test_legacy_or_rate_shape_without_cached_tier_is_unchanged():
    """Compat: an entry with only {input, output} keeps the plain blend."""
    assert zp._get_provider_cost("openrouter", "tencent/hy4-preview") == pytest.approx(
        0.834 * 0.75 + 2.501 * 0.25)


def test_or_slug_id_itself_also_resolves_the_cache_aware_rate():
    """The OR slug is a real inbound id (clients/canaries address it directly).

    Without an identity row the model spelling alone would bypass the
    cache-aware rate and fall through to the generic fallback (measured live:
    $0.135/M) — the same class of hole the hy4 entry documents.
    """
    assert zp._get_provider_cost("openrouter", CANONICAL_OR_MODEL) == pytest.approx(
        CACHE_AWARE_BLENDED, abs=1e-6)


# ── (a) explicit cache-capable upstream preference ──────────────────────────

def test_or_dispatch_payload_pins_cache_capable_upstreams(repo_config):
    body = _body()
    assert zp._apply_or_provider_pin("openrouter", body, CANONICAL_OR_MODEL) is True
    pref = body["provider"]
    assert pref["allow_fallbacks"] is True
    assert pref["order"][0] == "InferenceNet"
    assert set(pref["order"]) == {"InferenceNet", "Morph", "DekaLLM",
                                  "DeepInfra", "DeepSeek"}


def test_or_preference_helper_returns_order_and_allow_fallbacks(repo_config):
    assert zp._or_provider_preference(CANONICAL_OR_MODEL) == {
        "order": ["InferenceNet", "Morph", "DekaLLM", "DeepInfra", "DeepSeek"],
        "allow_fallbacks": True,
    }


def test_or_pin_order_comes_from_the_config_not_the_code(monkeypatch, tmp_path):
    """Config-driven: a different order in the file ⇒ a different payload."""
    custom = tmp_path / "or_upstream_order.json"
    custom.write_text(json.dumps({
        "version": 1,
        "models": {CANONICAL_OR_MODEL: {"order": ["ZzzUpstream", "AaaUpstream"],
                                        "allow_fallbacks": False}},
    }))
    monkeypatch.setattr(zp, "_OR_UPSTREAM_ORDER_PATH", str(custom))
    monkeypatch.setattr(zp, "_OR_PIN_DISABLE_FLAG", str(tmp_path / "no.flag"))
    zp._or_upstream_order_cache.update({"data": None, "ts": 0.0})
    assert zp._or_provider_preference(CANONICAL_OR_MODEL) == {
        "order": ["ZzzUpstream", "AaaUpstream"], "allow_fallbacks": False}


def test_or_pin_kill_switch_reverts_to_default_rotation(repo_config, monkeypatch, tmp_path):
    flag = tmp_path / ".disable_or_provider_pin"
    flag.write_text("")
    monkeypatch.setattr(zp, "_OR_PIN_DISABLE_FLAG", str(flag))
    body = _body()
    assert zp._or_provider_preference(CANONICAL_OR_MODEL) is None
    assert zp._apply_or_provider_pin("openrouter", body, CANONICAL_OR_MODEL) is False
    assert "provider" not in body


def test_or_pin_is_noop_for_a_model_the_config_does_not_cover(repo_config):
    body = _body("z-ai/glm-5.2")
    assert zp._apply_or_provider_pin("openrouter", body, "z-ai/glm-5.2") is False
    assert "provider" not in body


def test_or_pin_is_noop_for_non_openrouter_providers(repo_config):
    body = _body()
    assert zp._apply_or_provider_pin("deepseek", body, "deepseek-flash") is False
    assert "provider" not in body


def test_or_pin_respects_an_explicit_client_provider_field(repo_config):
    body = _body()
    body["provider"] = {"order": ["Novita"]}
    assert zp._apply_or_provider_pin("openrouter", body, CANONICAL_OR_MODEL) is False
    assert body["provider"] == {"order": ["Novita"]}


def test_or_pin_fails_open_without_a_config(no_config):
    body = _body()
    assert zp._or_provider_preference(CANONICAL_OR_MODEL) is None
    assert zp._apply_or_provider_pin("openrouter", body, CANONICAL_OR_MODEL) is False
    assert "provider" not in body


def test_or_pin_fails_open_with_a_corrupt_config(monkeypatch, tmp_path):
    bad = tmp_path / "or_upstream_order.json"
    bad.write_text("{not json")
    monkeypatch.setattr(zp, "_OR_UPSTREAM_ORDER_PATH", str(bad))
    monkeypatch.setattr(zp, "_OR_PIN_DISABLE_FLAG", str(tmp_path / "no.flag"))
    zp._or_upstream_order_cache.update({"data": None, "ts": 0.0})
    assert zp._or_provider_preference(CANONICAL_OR_MODEL) is None


def test_or_pin_is_wired_into_every_openrouter_dispatch_path():
    """The helper existing is not enough — it must guard the dial sites."""
    src = (ENGINE / "zai_proxy.py").read_text()
    calls = [ln for ln in src.splitlines()
             if "_apply_or_provider_pin(" in ln and not ln.strip().startswith("def ")]
    assert len(calls) >= 2, f"expected the pin at both OR dial sites, got {calls}"


# ── versioned config artifact ───────────────────────────────────────────────

def test_upstream_order_config_is_versioned_and_covers_v41_flash():
    data = json.loads(CONFIG.read_text())
    assert int(data["version"]) >= 1
    entry = data["models"][CANONICAL_OR_MODEL]
    assert entry["order"][0] == "InferenceNet"
    assert entry["allow_fallbacks"] is True


def test_upstream_order_config_names_only_published_openrouter_providers():
    """Every pinned upstream must exist in the published endpoint list."""
    published = {"InferenceNet", "Morph", "DekaLLM", "DeepInfra", "DeepSeek"}
    data = json.loads(CONFIG.read_text())
    for model, entry in data["models"].items():
        assert set(entry["order"]) <= published, (model, entry["order"])
