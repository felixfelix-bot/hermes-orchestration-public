#!/usr/bin/env python3
"""daily_spend tier derivation — every live lane maps to its own tier (t_d17e6137).

RED-first spec for the 2026-10-09 fix. `_spend_tier()` in zai_proxy.py carried a
HARDCODED key list, so every market-router lane (deepseek, chutes,
openai_codex, …) fell through to ``daily_spend.tier = 'unknown'``. By
2026-10-09 that bucket was the LARGEST single "tier" in the table —
$83.53 over 6,448 calls in one day — and it also starved
``realtime_pricing._measure_spend_tier()`` of a rate series for those lanes
(its query is ``WHERE tier = ?``, keyed by provider name).

The contract pinned here:

  1. the spend tier of a request is its LANE name, resolved against the live
     lane registry — ``flat_router.PROVIDER_MODELS`` (the candidacy gate every
     routed lane must appear in) ∪ ``flat_router.PROVIDER_TIER`` (the 5-tier
     pricing classification). Never a literal tuple;
  2. a lane NEW to the registry is never 'unknown' — no code change required,
     so the same drift cannot come back through a forgotten literal;
  3. DRIFT GUARD: every lane the proxy can actually dispatch must be present in
     that registry. A lane wired only into zai_proxy's dispatch maps (the
     ollama_cloud_3 / ollama_cloud_4 shape) would be recorded as 'unknown' —
     this test fails here instead, before a day of spend lands in the wrong
     bucket.

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
        scripts/engine/test_spend_tier_registry.py -q
"""
from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))


def _load(name: str):
    """Load THIS repo's engine module, never the deployed ~/.hermes/bot copy.

    flat_router bootstraps sys.path with ~/.hermes/bot (deployed layout), so a
    plain ``import`` can resolve the LIVE module and mask the repo change under
    test. Register under the canonical name so zai_proxy's lazy
    ``from flat_router import …`` resolves to this same repo object.
    """
    spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fr = _load("flat_router")
zp = _load("zai_proxy")

#: The lane universe, from its single source of truth.
REGISTRY = frozenset(fr.PROVIDER_MODELS) | frozenset(fr.PROVIDER_TIER)


# ── 1. every registered lane classifies as itself ───────────────────────────

def test_every_registered_lane_maps_to_a_non_unknown_tier():
    unclassified = sorted(n for n in REGISTRY if zp._spend_tier(n) == "unknown")
    assert not unclassified, (
        "these live lanes would be recorded as daily_spend tier='unknown': "
        f"{unclassified}"
    )


def test_registered_lane_keeps_its_own_name_as_the_tier():
    """The tier IS the lane name — realtime_pricing queries `WHERE tier = ?`."""
    for name in sorted(REGISTRY):
        assert zp._spend_tier(name) == name


def test_market_router_lanes_are_classified():
    """The exact lanes observed live in api_calls (30d census 2026-10-09)."""
    for lane in ("deepseek", "chutes", "openai_codex", "ollama_cloud_2",
                 "ollama_cloud_4", "neuralwatt", "routstrd", "routstr",
                 "opencode_go", "ours", "friend", "ollama_cloud",
                 "telnyx", "openrouter", "deepinfra", "ppq"):
        assert zp._spend_tier(lane) == lane, f"{lane} falls through to unknown"


# ── 2. drift: a NEW lane needs no code change to be classified ──────────────

def test_new_provider_tier_lane_is_not_unknown(monkeypatch):
    monkeypatch.setitem(fr.PROVIDER_TIER, "brand_new_lane", "per_token")
    assert zp._spend_tier("brand_new_lane") == "brand_new_lane"


def test_new_provider_models_lane_is_not_unknown(monkeypatch):
    monkeypatch.setitem(fr.PROVIDER_MODELS, "another_new_lane", {"vendor/model"})
    assert zp._spend_tier("another_new_lane") == "another_new_lane"


def test_spend_tier_source_has_no_hardcoded_lane_literals():
    """Ratchet: the literal tuple that caused this bug must not come back."""
    src = inspect.getsource(zp._spend_tier)
    offenders = sorted(n for n in REGISTRY if f'"{n}"' in src or f"'{n}'" in src)
    assert not offenders, (
        f"_spend_tier() hardcodes lane name(s) {offenders}; derive them from "
        "the lane registry (flat_router.PROVIDER_MODELS / PROVIDER_TIER)"
    )


# ── 3. DRIFT GUARD: everything dispatchable is registered ───────────────────

def _dispatchable_lanes() -> set[str]:
    """Lanes the proxy can serve a request on.

    External/ollama/opencode lanes come from the dispatch translation map and
    the external-provider map; the z.ai keys are dialed by ``_try_zai_key`` and
    are enumerated in the proxy's own ``_KEYED_LANES`` registry.
    """
    return (set(zp._PROVIDER_MODEL_NAMES) | set(zp.EXTERNAL_PROVIDERS)
            | set(zp._KEYED_LANES))


def test_dispatchable_lanes_are_all_in_the_lane_registry():
    missing = sorted(_dispatchable_lanes() - REGISTRY)
    assert not missing, (
        f"lane(s) {missing} can be dispatched but are absent from "
        "flat_router.PROVIDER_MODELS/PROVIDER_TIER — a request served on one "
        "is recorded as daily_spend tier='unknown' (the ollama_cloud_3/4 shape)"
    )


def test_dispatchable_lanes_all_classify():
    for lane in sorted(_dispatchable_lanes()):
        assert zp._spend_tier(lane) != "unknown", f"{lane} records as unknown"


# ── 4. the unknown path still exists, for genuinely unknown keys ────────────

def test_unregistered_key_is_unknown():
    for key in (None, "", "not_a_lane", "zai_ours", "manager", "worker"):
        assert zp._spend_tier(key) == "unknown", f"{key!r} should be unknown"
