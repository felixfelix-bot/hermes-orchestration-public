#!/usr/bin/env python3
"""Routstr / routstrd V4.1 lane wiring.

Why (2026-09-26): the flat router could not send ANY traffic through the two
Cashu-metered routstr lanes for the fleet's canonical workhorse model
``deepseek/deepseek-flash`` (DeepSeek **V4.1** flash):

  * ``PROVIDER_MODELS["routstr"]`` / ``["routstrd"]`` listed only the LEGACY
    ids (``deepseek/deepseek-v4-flash``, ``deepseek/deepseek-v4-pro``), so the
    canonical V4.1 id never became a candidate on either lane;
  * ``zai_proxy._PROVIDER_MODEL_NAMES`` had **no entry at all** for the
    routstr lanes, so a canonical id would have been forwarded VERBATIM
    (``deepseek/deepseek-flash`` → 404/400) instead of being translated to the
    id the lane actually advertises.

Precedent copied exactly — the 2026-09-25 ollama V4.1 wiring
(``docs/catalog-drift-ollama-deepseek-2026-09-25.md``, commits ``5e0ee7e`` /
``3b60b48``), including its hard-won lesson: **a lane added to
``PROVIDER_MODELS`` with no dispatch arm is chosen on price and then never
dispatched**. That is why (d) pins the dispatch arm + external-provider entry,
not just the registry.

Live probe 2026-09-26 (``curl -s -m 20 http://localhost:8008/v1/models``):
the local routstrd buy lane advertises 21 ids, including byte-exactly
``deepseek-v4.1-flash`` (DOT, not a dash: ``deepseek-v4.1-flash``) and
``tinfoil-deepseek-v4-1-flash``. The network model id we translate to is
therefore ``deepseek-v4.1-flash``.

Run: /usr/bin/python3 -m pytest scripts/engine/test_routstr_v41_lane_wiring.py -q
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parent

ROUTSTR_LANES = ("routstr", "routstrd")

CANONICAL = "deepseek/deepseek-flash"

#: The network model id the local routstrd buy lane advertises today
#: (curl -s -m 20 http://localhost:8008/v1/models, 2026-09-26). DOTTED "v4.1".
NETWORK_ID = "deepseek-v4.1-flash"

#: Ids each lane already served BEFORE this change — they must survive.
#: 2026-09-27 (pr/ds-v41-consolidation): "deepseek/deepseek-v4-flash" is REMOVED
#: from this list. It is now an ALIAS of the V4.1 canonical, so keeping it as a
#: lane-registered model is precisely the older-V4 path this consolidation
#: closes. deepseek-v4-pro stays — a different model.
EXISTING = ("glm-5.2", "glm-5.3", "kimi-k3", "deepseek/deepseek-v4-pro")

#: The legacy flash id — an alias of the canonical, never a lane model.
LEGACY_FLASH = "deepseek/deepseek-v4-flash"

#: Modules we MUST load from THIS repo (never the deployed ~/.hermes/bot copies).
_MOD_NAMES = ("zai_proxy", "flat_router")


def _load_repo_modules():
    """Load this repo's ``zai_proxy`` / ``flat_router`` and return them.

    WHY THIS IS A FUNCTION, NOT MODULE-LEVEL CODE: pytest imports EVERY test
    module during collection, *before* running any test. Registering repo
    copies in ``sys.modules`` at import time therefore swaps the module object
    out from under the whole engine suite — ``test_flat_router.py`` deliberately
    pins the DEPLOYED ``~/.hermes/bot/zai_proxy.py`` in ``sys.modules`` and
    relies on it for its ``TestTierResolution`` / health-gating cases, and ~20 of
    them fail if a sibling test module has already replaced it. Loading lazily
    inside a fixture and RESTORING the previous entries on teardown keeps this
    module's blast radius to its own tests (verified: the full engine suite is
    20 failed / 570 passed both with and without this file present, i.e. this
    module introduces no new failures).

    Returns ``(zai_proxy, flat_router, saved_sys_modules_entries)``.
    """
    saved = {n: sys.modules.get(n) for n in _MOD_NAMES}
    mods: dict[str, types.ModuleType] = {}
    for name in _MOD_NAMES:
        # flat_router puts ~/.hermes/bot ahead of its own directory on sys.path
        # (deployed-host layout) and resolves zai_proxy lazily at call time, so
        # a plain `import` picks up the DEPLOYED (stale) copies and masks the
        # repo change under test. Load by explicit path instead.
        for p in (str(ENGINE), str(ENGINE / "src")):
            if p not in sys.path:
                sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        # zai_proxy may re-order sys.path — put the repo dirs back in front so
        # flat_router resolves the in-repo helpers (router_state, src/*).
        for p in (str(ENGINE), str(ENGINE / "src")):
            sys.path.remove(p)
            sys.path.insert(0, p)
        mods[name] = mod
    return mods["zai_proxy"], mods["flat_router"], saved


@pytest.fixture(scope="module")
def engine():
    """Repo copies of zai_proxy + flat_router, with sys.modules restored after."""
    zp, fr, saved = _load_repo_modules()
    yield types.SimpleNamespace(zp=zp, fr=fr, canonical=CANONICAL,
                                network_id=NETWORK_ID)
    for name, prev in saved.items():
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev


# ── (a) the canonical id must make both lanes CANDIDATES ────────────────────

@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_advertises_v41_canonical(engine, lane):
    assert CANONICAL in engine.fr.PROVIDER_MODELS[lane], (
        f"{lane} does not advertise {CANONICAL!r} — the flat router can never "
        f"select this lane for the fleet workhorse model"
    )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_keeps_existing_models(engine, lane):
    """Wiring must ADD the canonical, never replace the live catalog."""
    missing = [m for m in EXISTING if m not in engine.fr.PROVIDER_MODELS[lane]]
    assert not missing, f"{lane} lost pre-existing models: {missing}"


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_select_provider_includes_lane(engine, lane):
    """End-to-end: the canonical id's candidate list must offer this lane."""
    cands = engine.fr.select_provider(CANONICAL)
    names = [c.name for c in cands]
    assert names, "select_provider returned an empty candidate list"
    assert lane in names, (
        f"select_provider({CANONICAL!r}) candidate list {names} omits {lane!r}"
    )


def test_select_provider_includes_both_lanes(engine):
    names = [c.name for c in engine.fr.select_provider(CANONICAL)]
    for lane in ROUTSTR_LANES:
        assert lane in names, f"{lane!r} missing from {names}"


# ── (b) dispatch-time translation to the ADVERTISED network id ──────────────

@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_has_translation_entry(engine, lane):
    zp = engine.zp
    assert lane in zp._PROVIDER_MODEL_NAMES, (
        f"zai_proxy._PROVIDER_MODEL_NAMES has no {lane!r} entry — a canonical "
        f"id would be forwarded verbatim (404) instead of translated"
    )
    assert zp._PROVIDER_MODEL_NAMES[lane][CANONICAL] == NETWORK_ID, (
        f"{lane} translates {CANONICAL!r} to "
        f"{zp._PROVIDER_MODEL_NAMES[lane].get(CANONICAL)!r}, expected the "
        f"advertised network id {NETWORK_ID!r}"
    )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_resolution_helper_returns_network_id(engine, lane):
    """`_resolve_model_for_provider` (the dispatch-time path) must translate."""
    assert engine.fr._resolve_model_for_provider(lane, CANONICAL) == NETWORK_ID


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_resolution_is_alias_aware(engine, lane):
    """A client short form must still reach the network id (canonicalize path)."""
    assert engine.fr._resolve_model_for_provider(
        lane, "deepseek-v4.1-flash") == NETWORK_ID


# ── (c) no legacy :0731 tag, no silent substitution ─────────────────────────

#: Ollama's retired COLON-tagged id (HTTP 410 on 2026-09-25). NOTE: chutes'
#: live slug "deepseek-ai/DeepSeek-V4-Flash-0731-TEE" legitimately contains
#: "0731" — the guard must target the retired ollama TAG, not the digits.
RETIRED_TAG = "deepseek-v4-flash:0731"


def test_no_retired_0731_tag_anywhere(engine):
    """The retired ollama colon-tag must not survive in ANY provider's map."""
    for prov, mapping in engine.zp._PROVIDER_MODEL_NAMES.items():
        for canon, native in mapping.items():
            assert native != RETIRED_TAG, (
                f"{prov}.{canon} still translates to the retired ollama tag "
                f"({native!r})"
            )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_has_no_colon_tagged_native(engine, lane):
    """routstrd/routstr advertise bare dotted ids — never a ':<tag>' form."""
    for canon, native in engine.zp._PROVIDER_MODEL_NAMES.get(lane, {}).items():
        assert ":" not in str(native), (
            f"{lane}.{canon} maps to a colon-tagged native id ({native!r}); "
            f"the lane advertises bare ids like {NETWORK_ID!r}"
        )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_no_legacy_flash_dispatch_key_on_lane(engine, lane):
    """The legacy flash id must not be a dispatch key on these lanes.

    DOCTRINE CHANGE 2026-09-27 (pr/ds-v41-consolidation): this test previously
    required the OPPOSITE ("no silent substitution" — the legacy id had to keep
    resolving to a genuinely older-V4 native id, or fail explicitly). That rule
    left ~20% of DeepSeek-family volume on older V4 weights. Legacy spellings now
    canonicalize to the single V4.1 canonical BEFORE a lane is chosen
    (flat_router.MODEL_ALIASES), which mirrors the vendor's own behaviour: the
    legacy names are accepted upstream and served with V4.1 Flash weights at
    Flash pricing. A lane re-introducing the legacy key would resurrect the
    older-V4 path, so its absence is now asserted.
    """
    mapping = engine.zp._PROVIDER_MODEL_NAMES.get(lane, {})
    assert LEGACY_FLASH not in mapping, (
        f"{lane} re-introduced the legacy key {LEGACY_FLASH!r} "
        f"(-> {mapping[LEGACY_FLASH]!r}); it aliases to {CANONICAL!r}"
    )
    # …and a legacy REQUEST still reaches the lane's V4.1 network id.
    assert engine.fr._resolve_model_for_provider(lane, LEGACY_FLASH) == NETWORK_ID, (
        f"{lane}: a legacy flash request must still dispatch as {NETWORK_ID!r}"
    )


def test_canonicalize_v41_forms(engine):
    cm = engine.fr.canonicalize_model
    assert cm("deepseek-v4.1-flash") == CANONICAL
    assert cm("deepseek/deepseek-v4.1-flash") == CANONICAL
    assert cm("deepseek-flash") == CANONICAL
    # 2026-09-27: every legacy/V4 spelling also resolves to the ONE canonical.
    assert cm("deepseek-v4-flash") == CANONICAL
    assert cm("deepseek/deepseek-v4-flash") == CANONICAL
    assert cm("deepseek/v4-flash") == CANONICAL
    assert cm("deepseek-v4-flash-0731") == CANONICAL
    assert cm("deepseek-v4-flash:0731") == CANONICAL


def test_canonicalize_is_idempotent_on_network_id(engine):
    """The lane's own advertised id must round-trip to the canonical."""
    assert engine.fr.canonicalize_model(NETWORK_ID) == CANONICAL


# ── (d) tier + dispatch arm (the 3b60b48 lesson) ────────────────────────────

@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_is_provider_tier_classified(engine, lane):
    """An unclassified routed lane is priced as a per-token lane by default.

    Mirrors scripts/engine/test_time_aware_pricing.py::
    TestProviderTierRegistry::test_all_providers_classified — every
    PROVIDER_MODELS key needs a PROVIDER_TIER entry.
    """
    assert lane in engine.fr.PROVIDER_TIER, f"{lane} has no PROVIDER_TIER entry"
    assert engine.fr.PROVIDER_TIER[lane] == "per_token", (
        f"{lane} tier is {engine.fr.PROVIDER_TIER.get(lane)!r} — routstr lanes "
        f"are Cashu-metered per-token"
    )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_has_dispatch_arm(engine, lane):
    """A lane with no dispatch arm is chosen on price and then never dispatched."""
    fn = engine.fr._make_dispatch_fn(lane)
    assert fn is not None, f"{lane} has NO dispatch function"
    assert fn.__name__ == "_dispatch_external", (
        f"{lane} dispatches via {fn.__name__}, not the external arm "
        f"(_try_external_single)"
    )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_is_a_known_external_provider(engine, lane):
    """The arm above calls `_try_external_single`, which needs this registry entry.

    Without it, the arm returns a falsy handler — exactly how the 2026-09-25
    ollama_cloud_4 addition was nearly broken (commit 3b60b48).
    """
    zp = engine.zp
    assert lane in zp.EXTERNAL_PROVIDERS, (
        f"{lane} missing from zai_proxy.EXTERNAL_PROVIDERS — the external "
        f"dispatch arm would return a falsy handler"
    )
    assert zp.EXTERNAL_PROVIDERS[lane].get("base_url"), (
        f"{lane} EXTERNAL_PROVIDERS entry has no base_url"
    )


@pytest.mark.parametrize("lane", ROUTSTR_LANES)
def test_lane_has_seed_rate(engine, lane):
    assert engine.fr._SEED_RATES.get(lane) == pytest.approx(1.00), (
        f"{lane} seed rate is {engine.fr._SEED_RATES.get(lane)!r}, expected 1.00"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
