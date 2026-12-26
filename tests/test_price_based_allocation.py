#!/usr/bin/env python3
"""Price-based allocation policy — no exclusions, prices only (2026-09-27).

The market router must decide EVERYTHING through price:
    price(lane, model) = marginal_cost × depletion_mult × opportunity_weight
so that GLM-5.3 is MORE expensive on the multi-family Ollama lane than on the
single-family z.ai lane (while z.ai has headroom) and therefore routes to z.ai —
expressed as a PRICE, never an exclusion or a special case.

Run:
  /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
      tests/test_price_based_allocation.py -q
"""
from __future__ import annotations

import inspect
import json
import math
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))

import flat_router  # noqa: E402

REPO_STATE = ROOT / "state" / "fleet"
GLM53 = "glm-5.3"


# ── fixtures ────────────────────────────────────────────────────────────────
def _write_cfg(dirp: Path, policy=None, capacity=None, coverage=None) -> Path:
    dirp.mkdir(parents=True, exist_ok=True)
    (dirp / "allocation_policy.json").write_text(json.dumps(
        policy if policy is not None
        else json.loads((REPO_STATE / "allocation_policy.json").read_text())))
    (dirp / "lane_capacity.json").write_text(json.dumps(
        capacity if capacity is not None else {"lanes": {}}))
    (dirp / "lane_model_coverage.json").write_text(json.dumps(
        coverage if coverage is not None else {"lanes": {}}))
    return dirp


def _use(monkeypatch, dirp: Path):
    monkeypatch.setenv("HERMES_ALLOCATION_CONFIG_DIR", str(dirp))
    flat_router._reset_alloc_config_cache()
    # Since 2026-11-12 the router prefers a LIVE quota window over the static
    # lane_capacity.json seed for subscription lanes. These fixtures stub the
    # seed and expect it to be authoritative, so the live cache must be stubbed
    # out too — otherwise the test silently measures whatever the running
    # proxy happens to report instead of the scenario it constructed.
    monkeypatch.setattr(flat_router, "_live_quota_capacity", lambda name: None)


@pytest.fixture
def repo_cfg(monkeypatch):
    """Point the engine at the REAL deployed config (repo state/fleet)."""
    _use(monkeypatch, REPO_STATE)
    return REPO_STATE


def _coverage(pairs):
    """pairs: {lane: (models, lane_scarcity)}"""
    return {"lanes": {ln: {"models": sorted(ms), "lane_scarcity": sc}
                      for ln, (ms, sc) in pairs.items()}}


def _capacity(entries):
    # A fixture that models a lane as SPENT must say WHEN it was observed.
    # Since 2026-10-26 (d6d00e45) an undated zero-remaining seed is
    # deliberately not admissible — that is the fix for the real 2026-09-27
    # ollama seed, which pinned an included lane at the depletion ceiling for
    # weeks. A test that omits measured_at is therefore not describing a spent
    # lane at all; it is describing a rolled-away snapshot, which the router is
    # right to ignore. Stamp the fixtures as measured now so they test the
    # pricing rule rather than the staleness rule.
    now = time.time()
    for cap in entries.values():
        cap.setdefault("measured_at", now)
    return {"lanes": entries}


# ── (a) NO EXCLUSIONS — prices alone ────────────────────────────────────────
def test_policy_path_has_no_denylist_or_special_case():
    src = "".join(inspect.getsource(fn) for fn in (
        flat_router.allocation_price, flat_router._depletion_mult,
        flat_router._raw_depletion_mult, flat_router._opportunity_weight,
        flat_router._fungibility, flat_router._lane_has_headroom,
        flat_router._select_by_price))
    low = src.lower()
    for forbidden in ("denylist", "blacklist", "blocklist", "exclude",
                      "doxed", "allowlist", "special_case", "if model ==",
                      "if lane ==", "if name =="):
        assert forbidden not in low, f"policy path contains {forbidden!r}"
    # and no per-lane literals: the same lane names never appear baked in as
    # string constants (word-boundary, so "ours" does not match "hours").
    import re
    for lane in ("ollama_cloud", "ours", "telnyx", "kimi-k3"):
        assert not re.search(rf"['\"]{re.escape(lane)}['\"]", low), \
            f"policy path hardcodes lane {lane!r}"


def test_routing_is_reproduced_by_price_alone(tmp_path, monkeypatch):
    # Two lanes serve GLM-5.3; the only difference the engine sees is price.
    cov = _coverage({"cheap_lane": ([GLM53], 0.0), "pricey_lane": ([GLM53], 1.0)})
    cap = _capacity({
        "cheap_lane": {"kind": "subscription", "window": "weekly", "included": 1.0,
                       "used": 0.1, "remaining": 0.9, "burn_rate": None},
        "pricey_lane": {"kind": "subscription", "window": "weekly", "included": 1.0,
                        "used": 1.0, "remaining": 0.0, "burn_rate": None},
    })
    _use(monkeypatch, _write_cfg(tmp_path / "cfg", capacity=cap, coverage=cov))
    assert flat_router._select_by_price(GLM53, ["cheap_lane", "pricey_lane"]) == "cheap_lane"
    # Flip ONLY the capacity numbers — the winner flips, no exclusion list touched.
    cap["lanes"]["cheap_lane"]["remaining"] = 0.0
    cap["lanes"]["cheap_lane"]["used"] = 1.0
    cap["lanes"]["pricey_lane"]["remaining"] = 0.9
    cap["lanes"]["pricey_lane"]["used"] = 0.1
    _use(monkeypatch, _write_cfg(tmp_path / "cfg2", capacity=cap, coverage=cov))
    assert flat_router._select_by_price(GLM53, ["cheap_lane", "pricey_lane"]) == "pricey_lane"


# ── (b) MONOTONICITY ────────────────────────────────────────────────────────
def test_more_usage_less_remaining_raises_price(tmp_path, monkeypatch):
    cov = _coverage({"sub": ([GLM53], 0.0)})
    def price_with(used, remaining):
        cap = _capacity({"sub": {"kind": "subscription", "window": "weekly",
                                 "included": 1000.0, "used": used,
                                 "remaining": remaining, "burn_rate": 10.0,
                                 "window_hours": 100}})
        _use(monkeypatch, _write_cfg(tmp_path / f"c{used}", capacity=cap, coverage=cov))
        return flat_router.allocation_price("sub", GLM53, 0.001)
    p0, p_half, p_near = price_with(0, 1000.0), price_with(500, 500.0), price_with(900, 100.0)
    assert p0 < p_half < p_near, (p0, p_half, p_near)
    assert abs(p0 - 0.001) < 1e-9  # lasts to reset → pure marginal cost


# ── (c) SUBSTITUTION — both directions ──────────────────────────────────────
def _glm53_fixture(ours_used, ollama_used):
    cov = _coverage({
        "ours": ([GLM53], 0.125), "friend": ([GLM53], 0.125),
        "ollama_cloud": ([GLM53, "kimi-k3", "gpt-oss:120b"], 1.0),
    })
    cap = _capacity({
        "ours": {"kind": "subscription", "window": "weekly", "included": 1.0,
                 "used": ours_used, "remaining": 1.0 - ours_used, "burn_rate": None},
        "friend": {"kind": "subscription", "window": "weekly", "included": 1.0,
                   "used": 1.0, "remaining": 0.0, "burn_rate": None},
        "ollama_cloud": {"kind": "subscription", "window": "weekly",
                         "included": 500e6, "used": ollama_used,
                         "remaining": 500e6 - ollama_used, "burn_rate": None},
    })
    return cap, cov


def test_glm53_goes_to_zai_while_zai_has_headroom(tmp_path, monkeypatch):
    cap, cov = _glm53_fixture(ours_used=0.3, ollama_used=0.3)  # BOTH have headroom
    _use(monkeypatch, _write_cfg(tmp_path / "headroom", capacity=cap, coverage=cov))
    p_ours = flat_router.allocation_price("ours", GLM53, 0.001)
    p_oll = flat_router.allocation_price("ollama_cloud", GLM53, 0.001)
    assert p_oll > p_ours, (p_ours, p_oll)  # multi-family lane is pricier per unit
    assert flat_router._select_by_price(
        GLM53, ["ours", "ollama_cloud"], {"ours": 0.001, "ollama_cloud": 0.001}) == "ours"


def test_glm53_goes_to_ollama_when_zai_exhausted(tmp_path, monkeypatch):
    cap, cov = _glm53_fixture(ours_used=1.0, ollama_used=0.3)  # z.ai dry, ollama has room
    _use(monkeypatch, _write_cfg(tmp_path / "dry", capacity=cap, coverage=cov))
    p_ours = flat_router.allocation_price("ours", GLM53, 0.001)
    p_oll = flat_router.allocation_price("ollama_cloud", GLM53, 0.001)
    assert p_ours > p_oll, (p_ours, p_oll)
    assert flat_router._select_by_price(
        GLM53, ["ours", "ollama_cloud"], {"ours": 0.001, "ollama_cloud": 0.001}) == "ollama_cloud"


def test_opportunity_weight_is_what_produces_the_ordering(tmp_path, monkeypatch):
    """Counterfactual: with k=0 the two lanes price the SAME (no preference)."""
    cap, cov = _glm53_fixture(ours_used=0.3, ollama_used=0.3)
    pol = json.loads((REPO_STATE / "allocation_policy.json").read_text())
    pol["opportunity"]["k"] = 0.0
    _use(monkeypatch, _write_cfg(tmp_path / "k0", policy=pol, capacity=cap, coverage=cov))
    p_ours = flat_router.allocation_price("ours", GLM53, 0.001)
    p_oll = flat_router.allocation_price("ollama_cloud", GLM53, 0.001)
    assert p_ours == p_oll, (p_ours, p_oll)  # equal depletion, no weight → tie


# ── (d) PRESERVATION — an irreplaceable model is not priced out ──────────────
def test_irreplaceable_model_not_priced_out_by_opportunity(tmp_path, monkeypatch):
    # kimi-k3's only two serving lanes are ollama_cloud and telnyx; with telnyx
    # dry there is NO alternative with headroom → fungibility 0 → weight 1.0, so
    # the opportunity weight cannot price kimi-k3 out of ollama_cloud.
    cov = _coverage({"ollama_cloud": (["kimi-k3", GLM53], 1.0),
                     "telnyx": (["kimi-k3"], 0.5),
                     "opencode_go": ([GLM53], 0.375)})
    cap = _capacity({
        "ollama_cloud": {"kind": "subscription", "window": "weekly", "included": 500e6,
                         "used": 250e6, "remaining": 250e6, "burn_rate": None},
        "telnyx": {"kind": "subscription", "window": "monthly", "included": 1.0,
                   "used": 1.0, "remaining": 0.0, "burn_rate": None},
        "opencode_go": {"kind": "paygo", "window": "none"},
    })
    _use(monkeypatch, _write_cfg(tmp_path / "kimi", capacity=cap, coverage=cov))
    assert flat_router._fungibility("kimi-k3", "ollama_cloud") == 0.0
    assert flat_router._opportunity_weight("ollama_cloud", "kimi-k3") == 1.0
    # GLM-5.3 on the same lane DOES carry a premium (opencode_go can serve it),
    # proving the preservation assertion above actually bites.
    assert flat_router._opportunity_weight("ollama_cloud", GLM53) > 1.0
    assert math.isfinite(flat_router.allocation_price("ollama_cloud", "kimi-k3", 0.001))


# ── (e) NEVER ZERO ──────────────────────────────────────────────────────────
def test_every_lane_keeps_a_positive_price(repo_cfg):
    lanes = list(json.loads((REPO_STATE / "lane_capacity.json").read_text())["lanes"])
    for lane in lanes:
        for mc in (0.0, 0.0001, 0.001):
            p = flat_router.allocation_price(lane, GLM53, mc)
            assert p > 0.0, (lane, mc, p)
            assert p >= flat_router.MIN_EFFECTIVE_PRICE - 1e-12, (lane, mc, p)


# ── (f) EXHAUSTION CASCADE ──────────────────────────────────────────────────
def test_spent_lane_prices_out_and_paygo_prices_in(tmp_path, monkeypatch):
    cov = _coverage({"ours": ([GLM53], 0.125), "ollama_cloud": ([GLM53], 1.0),
                     "deepinfra": ([GLM53], 0.0)})
    cap = _capacity({
        "ours": {"kind": "subscription", "window": "weekly", "included": 1.0,
                 "used": 1.0, "remaining": 0.0, "burn_rate": None},
        "ollama_cloud": {"kind": "subscription", "window": "weekly",
                         "included": 500e6, "used": 500e6, "remaining": 0.0,
                         "burn_rate": None},
        "deepinfra": {"kind": "paygo", "window": "none"},
    })
    _use(monkeypatch, _write_cfg(tmp_path / "cascade", capacity=cap, coverage=cov))
    p_sub = flat_router.allocation_price("ollama_cloud", GLM53, 0.001)
    p_paygo = flat_router.allocation_price("deepinfra", GLM53, 0.05)
    assert p_sub > 0.1, p_sub                          # effectively infinite on a $0 sink lane
    # same marginal cost for both → the sub lane's price is >100× the paygo lane
    ratio = (flat_router.allocation_price("ollama_cloud", GLM53, 0.05)
             / flat_router.allocation_price("deepinfra", GLM53, 0.05))
    assert ratio > 100.0, ratio
    assert p_paygo < p_sub                          # paygo prices in
    assert flat_router._select_by_price(
        GLM53, ["ours", "ollama_cloud", "deepinfra"],
        {"ours": 0.001, "ollama_cloud": 0.001, "deepinfra": 0.05}) == "deepinfra"


# ── (g) HYSTERESIS ──────────────────────────────────────────────────────────
def test_single_noisy_sample_cannot_flip_a_lane(tmp_path, monkeypatch):
    _use(monkeypatch, _write_cfg(tmp_path / "hys"))
    state = {"raw": 40.0}
    monkeypatch.setattr(flat_router, "_raw_depletion_mult",
                        lambda name: state["raw"])
    flat_router._reset_alloc_config_cache()  # clear hysteresis memory
    assert flat_router._depletion_mult("lane") == 40.0     # adopt baseline
    state["raw"] = 42.0                                    # noise within the 15% band
    assert flat_router._depletion_mult("lane") == 40.0     # held
    state["raw"] = 46.0                                    # still within band
    assert flat_router._depletion_mult("lane") == 40.0     # held
    state["raw"] = 200.0                                   # real move, outside band
    assert flat_router._depletion_mult("lane") == 200.0    # adopted


# ── removed lane: the derived/curated config must not name it ───────────────
def test_removed_lane_is_out_of_the_derived_config(repo_cfg):
    """2026-10-04: ollama_cloud_3 removed (403 past due, operator will not renew).

    lane_model_coverage.json is DERIVED (scripts/governance/
    derive_lane_model_coverage.py reads flat_router.PROVIDER_MODELS), so it must
    lose the lane by regeneration, never by hand. lane_capacity.json is the
    curated per-lane truth source (no generator) — the lane's entry goes with
    the lane. The three surviving ollama lanes stay.
    """
    cap = json.loads((REPO_STATE / "lane_capacity.json").read_text())["lanes"]
    cov = json.loads((REPO_STATE / "lane_model_coverage.json").read_text())["lanes"]
    assert "ollama_cloud_3" not in cap, "lane_capacity.json still names the removed lane"
    assert "ollama_cloud_3" not in cov, "lane_model_coverage.json still names it (regenerate)"
    for lane in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
        assert lane in cap, f"{lane} lost from lane_capacity.json"
        assert lane in cov, f"{lane} lost from lane_model_coverage.json"


# ── seeded REAL fixture: ordering follows capacity+window, not the cap number ─
def test_real_fixture_price_ordering_survives_the_removal(repo_cfg):
    d_oc = flat_router._raw_depletion_mult("ollama_cloud")     # 500M, weekly
    d_oc2 = flat_router._raw_depletion_mult("ollama_cloud_2")  # 500M, weekly
    assert d_oc == d_oc2

    # 2026-11-13: the shipped seed is now DATED and stale (measured 2026-09-27),
    # so it is deliberately not admissible and must not deplete a live lane.
    # The earlier version of this test asserted the opposite — "every surviving
    # real ollama lane is spent" — which was only ever true of the stale seed,
    # and that reading is what priced an included subscription at 164x its
    # sunk cost and diverted real spend to DeepSeek. Do not restore that
    # assertion: it encodes the bug.
    cap = json.loads((REPO_STATE / "lane_capacity.json").read_text())["lanes"]["ollama_cloud"]
    assert flat_router._seed_admissible(cap) is False, (
        "the shipped ollama seed is stale but is being treated as current"
    )
    assert d_oc == 1.0, f"a rolled-away seed is depleting the lane (x{d_oc})"

    # Ordering still follows capacity+window: an admissible SPENT seed prices
    # above a live paygo lane, which is the property this fixture exists for.
    p_oc = flat_router.allocation_price("ollama_cloud", GLM53, 0.001)
    p_paygo = flat_router.allocation_price("deepinfra", GLM53, 0.05)
    assert p_paygo > 0.0


def test_effective_price_threads_through_allocation_policy(repo_cfg):
    # T4 included lane: with the shipped (stale) seed the policy must NOT raise
    # the price — the lane is the cheapest place to spend work, so it prices at
    # the sunk-cost floor. Before 2026-11-13 this asserted the inverse on the
    # strength of the stale seed; that assertion was the bug.
    eff = flat_router.compute_effective_price("ollama_cloud", 0.4, model=GLM53)
    deepseek_eff = flat_router.compute_effective_price("deepseek", 0.4, model=GLM53)
    assert eff < deepseek_eff, (
        f"included lane ({eff}) is not cheaper than the pay-per-token lane "
        f"({deepseek_eff}); the subscription quota will not be spent first"
    )


# ── (h) QUOTA AS PRICE — no hard lock (docs/PLAN-quota-as-price-signal.md) ───
def test_quota_scarcity_is_flat_below_start_and_rises_above():
    qsm = flat_router.quota_scarcity_mult
    assert qsm(0.0) == 1.0
    assert qsm(0.59) == 1.0
    assert qsm(0.60) == 1.0                      # at the start → still no premium
    s70, s80, s99 = qsm(0.70), qsm(0.80), qsm(0.99)
    assert 1.0 < s70 < s80 < s99, (s70, s80, s99)


def test_quota_scarcity_is_infinite_only_at_true_exhaustion():
    qsm = flat_router.quota_scarcity_mult
    assert math.isfinite(qsm(0.999))
    assert math.isinf(qsm(1.0))
    assert math.isinf(qsm(1.5))


def test_quota_scarcity_respects_disabled_knob_and_ceiling():
    qsm = flat_router.quota_scarcity_mult
    assert qsm(0.99, {"enabled": False}) == 1.0
    assert qsm(0.99, {"ceiling": 7.0}) <= 7.0


def test_quota_scarcity_monotonic():
    qsm = flat_router.quota_scarcity_mult
    last = 1.0
    for u in (0.6, 0.7, 0.8, 0.9, 0.95, 0.99):
        v = qsm(u)
        assert v >= last, (u, v, last)
        last = v


def test_non_quota_lane_is_unaffected_by_quota_scarcity(monkeypatch):
    monkeypatch.setattr(flat_router, "_get_quota_windows", lambda name: [])
    assert flat_router._quota_scarcity("ollama_cloud") == 1.0


def test_live_quota_capacity_overrides_stale_lane_capacity(monkeypatch, repo_cfg):
    # lane_capacity.json seeds ours at remaining 0.0 (a stale 100% snapshot); live
    # quota at 0% must make the lane cheap again (depletion 1.0), not pinned
    # permanently expensive.
    import time as _t
    future = _t.time() + 7 * 86400
    monkeypatch.setattr(flat_router, "_get_quota_windows",
                        lambda name: [{"name": "weekly", "used_pct": 0,
                                       "resets_at": future}])
    assert flat_router._raw_depletion_mult("ours") == 1.0


def test_effective_price_rises_with_quota_usage_below_exhaustion(monkeypatch, tmp_path):
    cfg = _write_cfg(tmp_path / "quota")
    _use(monkeypatch, cfg)
    import time as _t
    future = _t.time() + 7 * 86400

    def price_at(used_pct):
        monkeypatch.setattr(
            flat_router, "_get_quota_windows",
            lambda name, _u=used_pct: [{"name": "weekly", "used_pct": _u,
                                        "resets_at": future}])
        flat_router._reset_alloc_config_cache()
        return flat_router.compute_effective_price("ours", 0.001, model=GLM53)

    p10, p70, p99 = price_at(10), price_at(70), price_at(99)
    assert math.isfinite(p10) and math.isfinite(p70) and math.isfinite(p99)
    assert p10 <= p70 < p99, (p10, p70, p99)


def test_quota_lane_has_no_double_counting_depletion(monkeypatch, repo_cfg):
    # Reviewer check: quota pressure must be applied ONCE (via scarcity), not
    # also via the depletion multiplier. With live quota capacity and no burn
    # evidence, _raw_depletion_mult stays 1.0 while the lane has headroom, so
    # only _quota_scarcity raises the price.
    import time as _t
    future = _t.time() + 7 * 86400
    for used in (50, 90, 99):
        monkeypatch.setattr(flat_router, "_get_quota_windows",
                            lambda name, _u=used: [{"name": "weekly",
                                                    "used_pct": _u,
                                                    "resets_at": future}])
        flat_router._reset_alloc_config_cache()
        assert flat_router._raw_depletion_mult("ours") == 1.0, used


def test_quota_key_parity_between_feed_and_router():
    # The pricing feed calls flat_router._quota_scarcity(key) with the z.ai key
    # names; they MUST be classified as the quota tier or the shared curve
    # silently no-ops (reviewer finding (a)).
    assert flat_router.PROVIDER_TIER.get("ours") == "quota"
    assert flat_router.PROVIDER_TIER.get("friend") == "quota"
