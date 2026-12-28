#!/usr/bin/env python3
"""Gate<->dial parity: `can_dispatch` / `chosen_lane` must match real lane
deliverability (2026-10-03, t_7b2f04d9).

Two live defects motivated these tests:

  FALSE ALLOW (phantom).  `/v1/dispatch_gate` returned
  `can_dispatch: true, chosen_lane: "opencode_go", $0.0016/M` while the
  executor listed opencode_go in `candidates_skipped_undeliverable` -- the
  price step trusted a single suspiciously-cheap finite lane the dispatch walk
  can never use. An undeliverable lane must NEVER be `chosen_lane`.

  FALSE HOLD.  The same gate returned `all_inf: true` ("no deliverable lane")
  while `deepseek/deepseek-flash` completed real content. A single missing
  price entry must not price a serving lane out of the market.

The contract pinned here: the gate's decision derives from the SAME
deliverability predicate the executor's candidate walk uses
(`flat_router.deliverability_of`), carried on the market quote as
`deliverable`.

Run: ~/.hermes/hermes-agent/venv/bin/python -m pytest \
        scripts/engine/test_dispatch_deliverability.py -q
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent


def _load_flat_router():
    """Load the repo-local flat_router by path (hermetic, in-repo)."""
    sys.path.insert(0, str(HERE))
    spec = importlib.util.spec_from_file_location(
        "flat_router_under_test", HERE / "flat_router.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["flat_router_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


fr = _load_flat_router()
deliverability_of = fr.deliverability_of


_DG_PATH = HERE / "src" / "dispatch_gate.py"
_spec = importlib.util.spec_from_file_location("dispatch_gate_under_test", _DG_PATH)
dg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dg)
evaluate_dispatch = dg.evaluate_dispatch


class _Cand:
    """Minimal stand-in for flat_router.ProviderCandidate."""

    def __init__(self, name, cost, dispatch=True):
        self.name = name
        self.model = name
        self.effective_cost = cost
        self.dispatch_fn = (lambda *a, **k: True) if dispatch else None
        self.reason = ""


def _quote(lanes, best=None, all_inf=False):
    """Build the market-quote dict the gate consumes."""
    lanes = list(lanes)
    dl = deliverability_of(lanes)
    best = best or lanes[0]
    return {
        "all_inf": all_inf,
        "deliverable": bool(dl["any"]),
        "deliverability": dl,
        "best_model": "deepseek/deepseek-flash",
        "best_provider": best.name,
        "best_lane": (dl["sane_lanes"][0] if dl["any"] and dl["sane_lanes"]
                      else None),
        "effective_price_per_m": best.effective_cost,
    }


def _gate(market, **kw):
    return evaluate_dispatch(
        estimated_tokens=200000,
        task_type="coding",
        urgency=kw.pop("urgency", "soon"),
        quota={"ours": {"used_pct": 100.0, "remaining": 0.0, "healthy": False},
               "friend": {"used_pct": 100.0, "remaining": 0.0, "healthy": False}},
        burn_rate_pct_per_hour={"ours": 0.0, "friend": 0.0},
        converged_rates={"ours": 0.001, "friend": 0.001},
        market=market,
        **kw,
    )


# -- deliverability_of -- the shared predicate -------------------------------

def test_phantom_allow_single_cheap_lane_is_not_trusted():
    """RED before the fix: one lane at a near-zero seed price was trusted."""
    dl = deliverability_of([_Cand("opencode_go", 0.0016)])
    assert dl["any"] is False, dl
    # Above the sanity floor (so it is countable) but below the single-lane
    # trust price -> not trusted as delivery evidence.
    assert dl["sane_lanes"] == ["opencode_go"]
    assert dl["dialable_lanes"] == ["opencode_go"]


def test_grounded_single_lane_is_trusted():
    dl = deliverability_of([_Cand("neuralwatt", 0.05)])
    assert dl["any"] is True, dl
    assert dl["sane_lanes"] == ["neuralwatt"]


def test_quorum_cheap_lanes_are_trusted():
    dl = deliverability_of([_Cand("deepseek", 0.005),
                            _Cand("ollama_cloud_2", 0.006)])
    assert dl["any"] is True, dl
    assert dl["sane_lanes"] == ["deepseek", "ollama_cloud_2"]


def test_all_inf_is_not_deliverable():
    dl = deliverability_of([_Cand("ours", float("inf")),
                            _Cand("friend", float("inf"))])
    assert dl["any"] is False
    assert dl["dialable_lanes"] == []


def test_zero_price_seed_is_not_a_price():
    dl = deliverability_of([_Cand("opencode_go", 0.0)])
    assert dl["any"] is False
    assert dl["dialable_lanes"] == ["opencode_go"]


# -- dispatch_gate -- decision surface ---------------------------------------

def test_gate_holds_on_untrusted_market_and_names_no_lane():
    """RED before the fix: gate ALLOWed + named the phantom lane."""
    q = _quote([_Cand("opencode_go", 0.0016)])
    assert q["deliverable"] is False
    out = _gate(q)
    assert out["can_dispatch"] is False, out
    assert out["chosen_lane"] is None
    assert "not deliverable" in out["reason"]


def test_gate_allows_and_names_lane_on_trusted_market():
    q = _quote([_Cand("neuralwatt", 0.05)])
    assert q["deliverable"] is True
    out = _gate(q)
    assert out["can_dispatch"] is True, out
    assert out["chosen_lane"] == "neuralwatt"
    assert out["recommended_model"] == "deepseek/deepseek-flash"


def test_gate_allows_on_quorum_of_cheap_lanes():
    q = _quote([_Cand("deepseek", 0.005), _Cand("ollama_cloud_2", 0.006)])
    out = _gate(q)
    assert out["can_dispatch"] is True, out


def test_legacy_market_without_deliverable_field_still_allows():
    """Back-compat: a quote predating `deliverable` must not hard-hold."""
    q = {"all_inf": False, "best_lane": "neuralwatt",
         "best_provider": "neuralwatt", "best_model": "deepseek/deepseek-flash",
         "effective_price_per_m": 0.02}
    out = _gate(q)
    assert out["can_dispatch"] is True, out


def test_all_inf_market_holds_with_price_reason():
    q = _quote([_Cand("ours", float("inf")), _Cand("friend", float("inf"))],
               all_inf=True)
    out = _gate(q)
    assert out["can_dispatch"] is False
    assert "priced out" in out["reason"]


def test_gate_ceiling_still_applies_when_deliverable():
    """A trusted-but-expensive lane above the `soon` ceiling still waits."""
    q = _quote([_Cand("neuralwatt", 0.9)])
    assert q["deliverable"] is True
    out = _gate(q, urgency="soon")
    assert out["can_dispatch"] is False
    assert "ceiling" in out["reason"]


# -- round-1 cold cross-family review findings (2026-10-04) -------------------
# The deepseek reviewer returned REQUEST_CHANGES on three concrete defects; the
# tests below pin each fix. The reviewer is not the only quote producer, so a
# HOLD must not trust the quote's own `best_lane`.

def test_gate_hold_never_names_a_lane_from_an_undeliverable_caller_quote():
    """Finding 2: deliverable=False + best_lane set must not report that lane."""
    q = {"all_inf": False, "deliverable": False,
         "deliverability": {"reason": "thin inventory: 1 sane priced lane"},
         "best_model": "deepseek/deepseek-flash",
         "best_provider": "opencode_go", "best_lane": "opencode_go",
         "effective_price_per_m": 0.0016}
    out = _gate(q)
    assert out["can_dispatch"] is False, out
    assert out["chosen_lane"] is None, out
    # Round-2: naming a provider is naming the lane that serves it.
    assert out["chosen_provider"] is None, out
    assert "not deliverable" in out["reason"]


def test_gate_all_inf_quote_never_names_a_lane():
    """Finding 2 (all_inf arm): +inf-everything quote that still carries a lane."""
    q = {"all_inf": True, "best_model": "deepseek/deepseek-flash",
         "best_provider": "opencode_go", "best_lane": "opencode_go",
         "effective_price_per_m": float("inf")}
    out = _gate(q)
    assert out["can_dispatch"] is False, out
    assert out["chosen_lane"] is None, out
    assert out["chosen_provider"] is None, out


def test_deliverability_of_uses_max_cost_for_a_duplicate_lane_name():
    """Finding 4a: `gathered` spans models, so one lane name can repeat.

    The single-lane grounding test must use the lane's MAX cost, not whichever
    occurrence happened to be appended first.
    """
    dl = deliverability_of([_Cand("deepseek", 0.004), _Cand("deepseek", 0.05)])
    assert dl["any"] is True, dl
    assert dl["sane_lanes"] == ["deepseek"]
    # First occurrence alone ($0.004 < $0.01) would have made this a thin HOLD.
    assert "grounded" in dl["reason"]


def test_quote_deliverable_names_the_trusted_lane_it_prices(monkeypatch):
    """Finding 4b: chosen_lane must be the lane whose price was quoted."""
    # opencode_go at a sub-sanity seed ($0.0004 < $0.0005) is dialable but NOT
    # a trusted price; neuralwatt @ $0.05 is the single grounded lane.
    table = {"m/cheap": [_Cand("opencode_go", 0.0004)],
             "m/trusted": [_Cand("neuralwatt", 0.05)]}

    def fake_select_provider(model=None, difficulty="medium",
                             caller_class="internal"):
        return list(table.get(model, []))

    monkeypatch.setattr(fr, "select_provider", fake_select_provider)
    q = fr.quote_for_models(["m/cheap", "m/trusted"])
    assert q["deliverable"] is True, q
    assert q["best_lane"] == q["best_provider"] == "neuralwatt", q
    assert q["effective_price_per_m"] == 0.05


def test_quote_undeliverable_names_neither_lane_nor_provider(monkeypatch):
    """Round-3 review: a HOLD quote must not name the provider either.

    A single sub-sanity lane is dialable-but-untrusted. The quote must clear
    BOTH best_lane and best_provider so no consumer can read a lane out of an
    ALLOW=false market (the round-3 drift branch).
    """
    table = {"m/thin": [_Cand("opencode_go", 0.0004)]}

    def fake_select_provider(model=None, difficulty="medium",
                             caller_class="internal"):
        return list(table.get(model, []))

    monkeypatch.setattr(fr, "select_provider", fake_select_provider)
    q = fr.quote_for_models(["m/thin"])
    assert q["deliverable"] is False, q
    assert q["best_lane"] is None, q
    assert q["best_provider"] is None, q
    assert "thin inventory" in q["deliverability"]["reason"]


def test_quote_names_a_sane_lane_behind_a_sub_sanity_first_candidate(monkeypatch):
    """Round-2 residual (F4b): the cheapest candidate for a model may be a
    sub-sanity seed while a grounded lane for the SAME model sits further down
    the (cheapest-first) candidate list. The quote must name the grounded lane,
    not the sub-sanity one — `by_model` alone records only the cheapest.
    """
    table = {"m/mixed": [_Cand("opencode_go", 0.0004),   # sub-sanity, cheapest
                         _Cand("neuralwatt", 0.05)]}     # grounded, trusted

    def fake_select_provider(model=None, difficulty="medium",
                             caller_class="internal"):
        return list(table.get(model, []))

    monkeypatch.setattr(fr, "select_provider", fake_select_provider)
    q = fr.quote_for_models(["m/mixed"])
    assert q["deliverable"] is True, q
    assert q["best_lane"] == q["best_provider"] == "neuralwatt", q
    assert q["effective_price_per_m"] == 0.05
    assert q["by_model"]["m/mixed"]["provider"] == "opencode_go"  # cheapest finite


# -- registry <-> dispatch translation parity (2026-10-10, t_b48a4afe) --------
# The GENERAL_ALIAS (`hermes/workhorse`) is a FLEET-INTERNAL id: it is not an
# upstream model slug on any lane, so every lane that DECLARES it must also
# carry a dispatch translation (`_PROVIDER_MODEL_NAMES[lane][alias]`). Without
# one, `_try_external_single` falls back to the verbatim id
# (`_PROVIDER_MODEL_NAMES.get(provider, {}).get(ext_model, ext_model)`) and the
# vendor answers HTTP 400. That misalignment is invisible to a price predicate:
# the lane IS funded and serving, its price IS finite (the alias seed), so it
# becomes the CHEAPEST candidate for the alias and every tier that resolves to
# the alias picks it -- surviving only on the tier fallback lane, and 503ing
# whenever that lane is the sole candidate. It is a REGISTRY/DISPATCH defect,
# not a pricing one; aligning the cost predicate cannot see it.
#
# Live defect this pins (2026-10-10): `PROVIDER_MODELS["deepseek"]` declared the
# alias, and `_MODEL_ID_TO_PROVIDER_ID["hermes/workhorse"]["deepseek"]` already
# named the native id ("deepseek-flash"), but `_PROVIDER_MODEL_NAMES["deepseek"]`
# had no entry:
#   [flat-router] trying deepseek model=hermes/workhorse
#   [flat-router] deepseek returned HTTP 400
#   -> 503 {"model": "hermes/workhorse", "candidates_tried": ["deepseek"]}
# and tier/coding-worker resolved to the alias (cheapest, $0.05 via deepseek)
# 3528 times, arming the tier fallback on every request.

import ast


def _module_dict(rel_path: str, name: str):
    """Literal-eval a top-level dict assignment from a sibling engine module.

    Source-level (AST) on purpose: `zai_proxy` is a server module with import
    side effects, and this contract is a property of the source text.
    """
    src = (HERE / rel_path).read_text()
    for node in ast.walk(ast.parse(src)):
        target = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        if isinstance(target, ast.Name) and target.id == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {rel_path}")


def _dispatch_map():
    return _module_dict("zai_proxy.py", "_PROVIDER_MODEL_NAMES")


def _cost_map():
    return _module_dict("zai_proxy.py", "_MODEL_ID_TO_PROVIDER_ID")


def _alias_lanes():
    """Lanes that DECLARE the fleet-internal general alias."""
    return sorted(lane for lane, models in fr.PROVIDER_MODELS.items()
                  if fr.GENERAL_ALIAS in models)


def test_general_alias_declaring_lanes_are_translated():
    """RED before the fix: `deepseek` declared the alias, had no translation."""
    missing = [lane for lane in _alias_lanes()
               if fr.GENERAL_ALIAS not in _dispatch_map().get(lane, {})]
    assert missing == [], (
        f"lane(s) declare {fr.GENERAL_ALIAS!r} but cannot dispatch it "
        f"(verbatim id -> HTTP 400): {missing}")


def test_general_alias_translation_matches_the_cost_map():
    """The cost-lookup id and the dispatch id for one (model, lane) must agree.

    Both maps name the provider-native id. Disagreement is how a wired-but-dead
    candidate is born: the cost map prices a lane that dispatch cannot address.
    """
    dmap, cmap = _dispatch_map(), _cost_map()
    bad = []
    for lane in _alias_lanes():
        cost_native = cmap.get(fr.GENERAL_ALIAS, {}).get(lane)
        disp_native = dmap.get(lane, {}).get(fr.GENERAL_ALIAS)
        if cost_native != disp_native:
            bad.append((lane, cost_native, disp_native))
    assert bad == [], f"(lane, cost_native, dispatch_native) mismatches: {bad}"


def test_general_alias_is_never_dispatched_verbatim():
    """A fleet-internal alias is not an upstream slug on any lane."""
    verbatim = [lane for lane in _alias_lanes()
                if _dispatch_map().get(lane, {}).get(fr.GENERAL_ALIAS)
                == fr.GENERAL_ALIAS]
    assert verbatim == [], f"lanes dispatch the alias verbatim: {verbatim}"
