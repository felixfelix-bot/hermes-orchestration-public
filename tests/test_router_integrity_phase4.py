#!/usr/bin/env python3
"""Phase 4 router-integrity regression suite (t_0b25ccf3).

Follow-up to docs/PLAN-spend-guardrails-2026-10-03.md §4 Phase 4 + §5 Deferred.
Four defects, each measured live on 2026-10-03:

  D1  ghost no-key lanes (`friend`, `deepinfra`) were still dialed as bounded
      last-resort candidates - fuel for the "all providers exhausted" storm
      (friend ~1350 dispatch_fail, deepinfra no key).

  D2  ``provider_probe`` marks exhausted lanes HEALTHY: a lane whose real dial
      returns 402 (neuralwatt/ppq/chutes/openrouter) still answers 200 on the
      cheap ``/models`` probe, and the cheap ticks RESET the failure streak, so
      ``failure_streak`` never reaches FAIL_TH -> ``healthy`` stays True ->
      ``periodic_readmit`` re-admits a dead lane and burns the candidate budget.

  D3  ``resolve_tier`` resolved ``tier/coding-worker`` to a dead ``glm-5.3``
      because the resolver only rejected a first candidate priced to +inf; it
      never checked whether that candidate had a *deliverable* lane at all.

  D4  an empty-200 from a paid lane marked the lane FUNDED+HEALTHY and returned
      False, so every subsequent request re-dialed the same paid lane - the
      "deepseek returned empty 200 - retrying next candidate" amplifier.

Each test is written to FAIL against the pre-fix code.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
import types
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
PROBE = ROOT / "scripts" / "fleet" / "provider_probe.py"


def _load_by_path(mod_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_cached(mod_name: str, path: Path):
    """Load the engine module by PATH under a private name, cached.

    Not via ``import router_state``/``import flat_router``: another test module
    (tests/test_feed_quota_price.py) imports the LIVE deployed copy from
    ~/.hermes/..., which then wins in sys.modules and leaves this suite running
    against stale code (probe_healthy_names without require_generation). Loading
    by path keeps this file order-independent.
    """
    if str(ENG) not in sys.path:
        sys.path.insert(0, str(ENG))
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    return _load_by_path(mod_name, path)


def _router_state():
    return _load_cached("router_state_phase4_test", ENG / "router_state.py")


def _flat_router():
    return _load_cached("flat_router_phase4_test", ENG / "flat_router.py")


def _zai_proxy():
    return _load_cached("zp_phase4_test", ENG / "zai_proxy.py")


# ------------------------------- D1 ----------------------------------------
@dataclass
class _Cand:
    name: str
    dispatch_fn: object = object
    effective_cost: float = float("inf")


HEALTH = {
    # name: (probe_bad, key_ok, funded, disabled, has_key)
    "healthy":   (False, True,  True,  False, True),
    "no_key":    (False, True,  True,  False, False),
    "ghost":     (False, True,  True,  False, False),
    "key_bad":   (False, False, True,  False, True),
    "disabled":  (False, True,  True,  True,  True),
}


def _fake_flat_router() -> types.ModuleType:
    m = types.ModuleType("flat_router")

    def g(n, i, d):
        return HEALTH.get(n, (False, True, True, False, True))[i] if n in HEALTH else d

    m._probe_says_unhealthy = lambda n: g(n, 0, False)
    m._is_key_healthy = lambda n: g(n, 1, True)
    m._is_provider_funded = lambda n: g(n, 2, True)
    m._is_manually_disabled = lambda n: g(n, 3, False)
    m._lane_has_key = lambda n: g(n, 4, True)
    return m


def test_d1_last_resort_never_dials_a_no_key_ghost_lane():
    zp = _zai_proxy()
    real = sys.modules.get("flat_router")
    sys.modules["flat_router"] = _fake_flat_router()
    try:
        cands = [_Cand("ghost"), _Cand("no_key"), _Cand("healthy"),
                 _Cand("key_bad"), _Cand("disabled")]
        order = zp._last_resort_candidates(cands, 5)
        assert "ghost" not in order, order
        assert "no_key" not in order, order
        assert "healthy" in order
        # A no-key lane is never returned even when it is the ONLY candidate:
        # dialing it can only ever produce a dispatch_fail.
        assert zp._last_resort_candidates([_Cand("ghost")], 2) == []
    finally:
        if real is not None:
            sys.modules["flat_router"] = real
        else:
            sys.modules.pop("flat_router", None)


def test_d1_last_resort_still_ranks_health_first():
    """The existing contract (healthy first, fallback excluded) is preserved."""
    zp = _zai_proxy()
    real = sys.modules.get("flat_router")
    sys.modules["flat_router"] = _fake_flat_router()
    try:
        order = zp._last_resort_candidates(
            [_Cand("disabled"), _Cand("key_bad"), _Cand("healthy"),
             _Cand("fallback", dispatch_fn=None)], 2)
        assert len(order) == 2
        assert order[0] == "healthy"
        assert order[1] == "key_bad"
        assert "fallback" not in order
    finally:
        if real is not None:
            sys.modules["flat_router"] = real
        else:
            sys.modules.pop("flat_router", None)


def test_d1_lane_has_key_predicate(monkeypatch):
    """The key registry that decides what is a ghost (zai_proxy)."""
    zp = _zai_proxy()
    monkeypatch.setattr(zp, "KEYS", {"ours": "zai-key", "friend": ""})
    monkeypatch.setattr(zp, "_EXTERNAL_KEYS",
                        {"deepseek": "sk-x", "deepinfra": ""})
    monkeypatch.setattr(zp, "_OLLAMA_CLOUD_KEYS", [("ollama_cloud", "ok-k")])
    assert zp._lane_has_key("ours") is True          # z.ai subscription key
    assert zp._lane_has_key("friend") is False       # key deleted -> ghost
    assert zp._lane_has_key("deepseek") is True      # external API key
    assert zp._lane_has_key("deepinfra") is False    # no key configured
    assert zp._lane_has_key("ollama_cloud") is True
    assert zp._lane_has_key("telnyx") is True        # keyless demo endpoint
    # Outside the key registry: stay optimistic so a future lane is never
    # silently dropped by a registry gap.
    assert zp._lane_has_key("brand_new_lane") is True


def test_d1_flat_router_lane_has_key_is_optimistic_on_failure(monkeypatch):
    fr = _flat_router()
    # zai_proxy predicate missing -> optimistic
    monkeypatch.setattr(fr, "_resolve", lambda name: None)
    assert fr._lane_has_key("anything") is True
    # present -> delegate
    monkeypatch.setattr(fr, "_resolve",
                        lambda name: (lambda n: n != "ghost"))
    assert fr._lane_has_key("ghost") is False
    assert fr._lane_has_key("ok") is True

    def _boom(_n):
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(fr, "_resolve", lambda name: _boom)
    assert fr._lane_has_key("anything") is True


# ------------------------------- D2 ----------------------------------------
def _probe_module():
    spec = importlib.util.spec_from_file_location("provider_probe", PROBE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["provider_probe"] = mod
    spec.loader.exec_module(mod)
    return mod


def _tick(mod, state, name, **rec):
    """One probe tick against the provider->record state MAP (as main() uses it)."""
    rec.setdefault("provider", name)
    rec.setdefault("ts", int(time.time()))
    out = mod._merge_hysteresis(state, rec)
    state[name] = out
    return out


def test_d2_deep_failure_survives_cheap_ticks():
    """A 402 on the real generation must not be erased by an OK /models tick."""
    mod = _probe_module()
    state: dict = {}
    for _ in range(3):
        rec = _tick(mod, state, "ppq", ok=False, http=402, deep_http=402,
                    error="deep HTTP 402")
    assert rec["healthy"] is False, rec
    assert rec.get("gen_ok") is False, rec
    assert rec.get("gen_fail_streak", 0) >= mod.FAIL_TH, rec

    # Now cheap (reachable) ticks — the failure streak used to be reset here.
    for _ in range(3):
        rec = _tick(mod, state, "ppq", ok=True, http=200)
    assert rec["healthy"] is False, (
        "cheap /models 200 erased the deep 402 failure -> lane re-admitted")
    assert rec.get("gen_ok") is False, rec


def test_d2_deep_success_clears_the_generation_latch():
    mod = _probe_module()
    state: dict = {}
    rec = _tick(mod, state, "ppq", ok=False, http=402, deep_http=402)
    for _ in range(2):
        rec = _tick(mod, state, "ppq", ok=True, http=200)
    assert rec["healthy"] is False, rec
    rec = _tick(mod, state, "ppq", ok=True, http=200, deep_http=200)
    assert rec.get("gen_ok") is True, rec
    assert rec.get("gen_fail_streak") == 0, rec
    assert rec["healthy"] is True


def test_d2_cheap_only_lane_has_no_generation_latch():
    """ours/friend are CHEAP_ONLY: absent deep fields must not mark them dead."""
    mod = _probe_module()
    state: dict = {}
    rec = _tick(mod, state, "ours", ok=True, http=200)
    assert rec["healthy"] is True
    assert rec.get("gen_ok") is None
    rec = _tick(mod, state, "ours", ok=True, http=200)
    assert rec["healthy"] is True


def test_d2_single_ambiguous_deep_failure_does_not_latch():
    """A lone deep TIMEOUT (ambiguous) must not latch like a real 402 does.

    Only a 402/403 is definitive funding/auth evidence. A probe-model timeout
    (or a retired probe model's 410) must keep the ordinary FAIL_TH hysteresis,
    so a stale probe *model* never silently removes a lane that still serves.
    """
    mod = _probe_module()
    state: dict = {}
    for _ in range(2):
        _tick(mod, state, "ppq", ok=True, http=200)   # establish healthy
    assert state["ppq"]["healthy"] is True
    rec = _tick(mod, state, "ppq", ok=False, http=200, deep_http=-1,
                error="timeout")
    assert rec.get("gen_ok") is False, rec
    assert rec.get("gen_dead") is False, rec
    rec = _tick(mod, state, "ppq", ok=True, http=200)
    assert rec["healthy"] is True, rec


def test_d2_sustained_ambiguous_deep_failures_latch():
    """Two consecutive ambiguous deep failures still latch via FAIL_TH."""
    mod = _probe_module()
    state: dict = {}
    for _ in range(2):
        _tick(mod, state, "ppq", ok=True, http=200)
    rec: dict = {}
    for _ in range(2):
        rec = _tick(mod, state, "ppq", ok=False, http=200, deep_http=-1)
    assert rec.get("gen_dead") is True, rec
    assert rec["healthy"] is False, rec


def test_d2_probe_healthy_names_can_require_a_real_generation(
        monkeypatch, tmp_path):
    rs = _router_state()
    probe = tmp_path / "provider_probe.json"
    now = time.time()
    probe.write_text(json.dumps({
        "cheap_ok_only": {"ts": now, "ok": True},
        "gen_ok":        {"ts": now, "ok": True, "gen_ok": True},
        "gen_dead":      {"ts": now, "ok": True, "gen_ok": False},
    }))
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    assert {"cheap_ok_only", "gen_ok"} <= rs.probe_healthy_names(now=now)
    gen = rs.probe_healthy_names(now=now, require_generation=True)
    assert gen == {"gen_ok"}, gen


def test_d2_funding_readmit_demands_a_real_generation(monkeypatch, tmp_path):
    """A 402'd lane may only come back on a fresh REAL-generation probe."""
    rs = _router_state()
    probe = tmp_path / "provider_probe.json"
    now = time.time()
    probe.write_text(json.dumps({
        "cheap_only": {"ts": now, "ok": True},
        "recovered":  {"ts": now, "ok": True, "gen_ok": True},
    }))
    monkeypatch.setattr(rs, "PROBE_HEALTH_PATH", str(probe))
    monkeypatch.setattr(rs, "disabled_flag_path",
                        lambda n: tmp_path / f".key_disabled_{n}")
    rs.provider_health.clear()
    rs.provider_health["cheap_only"] = {"funded": False, "last_402": now - 1000}
    rs.provider_health["recovered"] = {"funded": False, "last_402": now - 1000}

    n = rs.readmit_stale_funding(min_age_s=1, now=now)
    assert n == 1, n
    assert rs.is_provider_funded("recovered") is True
    assert rs.is_provider_funded("cheap_only") is False, (
        "a /models-only probe re-admitted a 402'd lane")


# ------------------------------- D3 ----------------------------------------
def _tier_cfg():
    return ({"tiers": {"tier/coding-worker": {
                "candidates": ["glm-5.3", "deepseek/deepseek-flash"],
                "fallback_model": "deepseek/deepseek-flash",
                "max_empty_rate": 0.01,
            }},
             "stickiness_ttl_hours": 24,
             "hysteresis_switch_cost_ratio": 0.75,
             "stickiness_max_sessions": 100,
             "empty_rate_window_hours": 6,
             "empty_rate_min_samples": 50,
             }, {"models": {}})


def test_d3_resolver_skips_a_model_with_no_deliverable_lane(monkeypatch):
    fr = _flat_router()
    monkeypatch.setattr(fr, "_tier_registry", lambda: _tier_cfg())
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_passes_benchmarks",
                        lambda model, tier, bench: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))

    ghost = _Cand("ghost", effective_cost=0.001)
    real = _Cand("deepseek", effective_cost=0.3)

    def _fake_select(model, **kw):
        return [ghost] if model == "glm-5.3" else [real]

    monkeypatch.setattr(fr, "select_provider", _fake_select)
    monkeypatch.setattr(fr, "_lane_has_key", lambda n: n != "ghost", raising=False)

    model, reason, cost, considered = fr._tier_resolve_uncached("tier/coding-worker")
    assert model == "deepseek/deepseek-flash", (model, reason, considered)
    assert any(c.get("model") == "glm-5.3"
               and c.get("rejected") == "no_deliverable_lane"
               for c in considered), considered


def test_d3_resolver_still_prefers_the_cheapest_deliverable(monkeypatch):
    fr = _flat_router()
    monkeypatch.setattr(fr, "_tier_registry", lambda: _tier_cfg())
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_passes_benchmarks",
                        lambda model, tier, bench: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))
    monkeypatch.setattr(fr, "select_provider",
                        lambda model, **kw: [_Cand("lane", effective_cost=0.05)])
    monkeypatch.setattr(fr, "_lane_has_key", lambda n: True, raising=False)

    model, reason, cost, _ = fr._tier_resolve_uncached("tier/coding-worker")
    assert model == "glm-5.3"
    assert reason == "cheapest_qualified"


def test_d3_tier_fallback_lanes_skip_no_key_ghosts(monkeypatch):
    fr = _flat_router()
    monkeypatch.setattr(fr, "_tier_registry", lambda: _tier_cfg())
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_model_passes_benchmarks",
                        lambda model, tier, bench: False)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))
    monkeypatch.setattr(fr, "select_provider",
                        lambda model, **kw: [_Cand("ghost", effective_cost=0.01)])
    monkeypatch.setattr(fr, "_lane_has_key", lambda n: False, raising=False)

    lanes = fr.tier_fallback_lanes("tier/coding-worker", "deepseek/deepseek-flash")
    assert lanes == [], lanes


# ------------------------------- D4 ----------------------------------------
def test_d4_empty_200_records_a_lane_backoff():
    rs = _router_state()
    rs.reset_empty200()
    now = 1000.0
    assert rs.empty200_penalty("deepseek", "deepseek/deepseek-flash", now=now) == 1.0
    rs.record_empty_200("deepseek", "deepseek/deepseek-flash", now=now)
    mult = rs.empty200_penalty("deepseek", "deepseek/deepseek-flash", now=now + 1)
    assert mult > 1.0, mult
    assert rs.empty200_penalty("deepseek", "deepseek/deepseek-pro", now=now + 1) == 1.0
    assert rs.empty200_penalty(
        "deepseek", "deepseek/deepseek-flash",
        now=now + rs.EMPTY200_TTL_S + 1) == 1.0


def test_d4_empty_200_is_suppressed_while_backoffed():
    rs = _router_state()
    rs.reset_empty200()
    now = 2000.0
    assert rs.empty200_backoffed("openrouter", "glm-5.3", now=now) is False
    rs.record_empty_200("openrouter", "glm-5.3", now=now)
    assert rs.empty200_backoffed("openrouter", "glm-5.3", now=now + 1) is True
    assert rs.empty200_backoffed("openrouter", "glm-5.3",
                                 now=now + rs.EMPTY200_TTL_S + 1) is False


def test_d4_select_provider_prices_up_a_backoffed_lane(monkeypatch):
    """The empty-200 backoff must actually reach the market price (D4)."""
    fr = _flat_router()
    monkeypatch.setattr(fr, "PROVIDER_MODELS",
                        {"deepseek": {"deepseek/deepseek-flash"}})
    monkeypatch.setattr(fr, "_passes_live_catalog_guard", lambda n, m: True)
    monkeypatch.setattr(fr, "_get_effective_cost", lambda n, m, d: 1.0)
    monkeypatch.setattr(fr, "_apply_exhaust_weight", lambda n, c: c)
    monkeypatch.setattr(fr, "_garbage_mult_or_one", lambda n, m: 1.0)
    monkeypatch.setattr(fr, "_make_dispatch_fn",
                        lambda n: (lambda *a, **k: True))
    monkeypatch.setattr(fr, "_lane_has_key", lambda n: True, raising=False)
    monkeypatch.setattr(fr, "_router_state", types.SimpleNamespace(
        empty200_penalty=lambda n, m: 5.0, last_good_provider={},
        HYSTERESIS_BAND=0.15))
    cands = fr.select_provider("deepseek/deepseek-flash", task_type="coding",
                               caller_class="internal")
    assert cands and cands[0].name == "deepseek", cands
    assert cands[0].effective_cost == 5.0, cands[0].effective_cost


def test_d4_empty_200_branch_no_longer_marks_the_lane_healthy():
    """The paid-lane amplifier: empty 200 must price the lane up, not heal it."""
    src = (ENG / "zai_proxy.py").read_text()
    anchor = "empty 200 — retrying next candidate"
    assert anchor in src, "empty-200 retry branch moved - update this guard"
    window = src[src.index(anchor) - 900:src.index(anchor) + 260]
    assert "record_empty_200" in window, (
        "empty 200 must record a per-(lane,model) backoff")
    assert "_mark_funded(provider_name)" not in window, (
        "empty 200 must not mark a lane FUNDED (it multiplies paid calls)")


def test_d4_empty200_key_matches_the_select_lookup():
    """The recorded empty-200 key MUST equal the price-lookup key (cold-review
    round-1 blocker 2, t_0b25ccf3).

    The handler records ``record_empty_200(lane, actual_model)`` where
    ``actual_model = _PROVIDER_MODEL_NAMES[lane].get(resolved, resolved)`` and
    ``resolved`` is the candidate's ``_cand.model``. ``select_provider`` looks
    the penalty up with ``_resolve_model_for_provider(lane, model_id)``. These
    agree iff the provider translation is idempotent on an already-resolved
    name; regress here and the backoff silently never applies.
    """
    fr = _flat_router()
    zp = _zai_proxy()
    for lane, client in (("deepseek", "deepseek/deepseek-flash"),
                         ("openrouter", "deepseek/deepseek-v4-flash"),
                         ("opencode_go", "deepseek-v4-pro")):
        model_id = fr.canonicalize_model(client) or client
        lookup = fr._resolve_model_for_provider(lane, model_id)  # price lookup
        mapping = zp._PROVIDER_MODEL_NAMES.get(lane, {})
        actual = mapping.get(lookup, lookup)  # what the handler records
        assert actual == lookup, (lane, client, actual, lookup)


# ------------------------------- D3 (fail-closed) ---------------------------
def test_d3_deliverable_lanes_fail_closed_on_missing_dispatch_fn(monkeypatch):
    """A candidate object with NO dispatch_fn attribute must not be deliverable.

    (cold-review round-1 major 3, t_0b25ccf3)
    """
    fr = _flat_router()
    monkeypatch.setattr(fr, "_lane_has_key", lambda n: True, raising=False)
    no_arm = types.SimpleNamespace(name="lane", effective_cost=0.1)
    assert fr._deliverable_lanes([no_arm]) == []
    explicit_none = types.SimpleNamespace(name="lane", effective_cost=0.1,
                                          dispatch_fn=None)
    assert fr._deliverable_lanes([explicit_none]) == []
    ok = types.SimpleNamespace(name="lane", effective_cost=0.1,
                               dispatch_fn=lambda *a, **k: True)
    assert fr._deliverable_lanes([ok]) == [ok]
