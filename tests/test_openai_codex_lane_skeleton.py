#!/usr/bin/env python3
"""openai_codex lane — internal-only sold-gate + registry skeleton (t_c6be1643).

What this pins (and why each assertion exists):

  1. SOLD-GATE. The ChatGPT-subscription Codex lane may never serve
     ``caller_class="sold"`` (the routstr public sell chain, which enters via
     the 9097 tag-sidecar that injects ``X-Priority: sold``). Reselling
     ChatGPT-subscription quota breaches the OpenAI ToS and risks an account
     ban for the whole fleet — the same class of exposure as the z.ai tier
     wall. ``flat_router.DOXED_PROVIDERS`` is a lane-AVAILABILITY filter
     consulted at the candidate-build step, BEFORE any price gate, so no
     market pressure can route a sold request onto the lane. It must stay
     inert for ``caller_class="internal"``.
  2. REGISTRY. Every touch-point a lane needs, or the lane is
     "chosen on price and then never dispatched": ``PROVIDER_MODELS``
     (candidacy), ``PROVIDER_TIER`` (``included`` — a subscription, not
     PAYGO), ``_SEED_RATES`` (small positive, NEVER $0: a $0 seed on a
     flat-rate lane would win every argmin, and a MISSING key silently prices
     the lane out at the 999.0 default),
     ``_FLAT_RATE_PROVIDERS`` (skip the balance read a subscription has no
     equivalent of), ``zai_proxy._PROVIDER_MODEL_NAMES`` (dispatch
     translation) and the ``_make_dispatch_fn`` arm.
  3. NON-VACUITY. Positive controls accompany every negative assertion: a
     non-doxed lane must still reach a sold caller, and the pre-existing
     external dispatch arm must still be selected for the lanes it owns — so a
     gate that "passes" by rejecting everything cannot pass this file.

Engine-loading note: the repo copies are loaded lazily inside a fixture and
``sys.modules`` is restored on teardown. Loading them at import time would
replace the module objects pytest already collected for the engine suite
(``scripts/engine/test_flat_router.py`` deliberately pins the DEPLOYED
``~/.hermes/bot/zai_proxy.py`` and depends on it) — the ~20 spurious failures
documented in the flat-router skill.

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
        tests/test_openai_codex_lane_skeleton.py -q
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"

LANE = "openai_codex"

#: The Codex-route catalog the lane registers (bare ids — the Codex backend
#: accepts them verbatim, so canonical == native). Live catalog observed
#: 2026-10-06 via GET /backend-api/codex/models?client_version=1.0.0.
CATALOG = (
    "gpt-5.5",
    "gpt-5.6-sol",
    "gpt-5.6-terra",
    "gpt-5.6-luna",
    "gpt-6-sol",
    "gpt-6.1-sol",
    "gpt-6-luna",
    "gpt-6-astra",
    "gpt-reserve",
    "codex-auto-review",
)

#: Slugs the Codex backend rejects outright (HTTP 400 "not supported when using
#: Codex with a ChatGPT account") — registering one would be a guaranteed-400
#: lane entry. Includes the older slugs that were previously in the catalog and
#: are now dead.
DEAD_SLUGS = (
    "gpt-5.2-codex", "gpt-5.1-codex-max", "gpt-5.1-codex-mini",
    "gpt-5.3-codex", "gpt-5.3-codex-spark", "gpt-5.4", "gpt-5.4-mini",
)

#: A model a NON-doxed lane serves — the positive control for the sold gate.
NON_DOXED_LANE = "deepseek"
NON_DOXED_MODEL = "deepseek/deepseek-flash"

_MOD_NAMES = ("zai_proxy", "flat_router")


def _load_repo_modules():
    """Load THIS repo's engine copies and remember what to restore.

    Returns ``(zai_proxy, flat_router, saved_sys_modules)``. Lazy on purpose —
    see the module docstring.
    """
    saved = {n: sys.modules.get(n) for n in _MOD_NAMES}
    mods: dict[str, types.ModuleType] = {}
    for name in _MOD_NAMES:
        # flat_router puts ~/.hermes/bot ahead of its own directory on
        # sys.path (deployed-host layout) and resolves zai_proxy lazily at call
        # time, so a plain `import` would pick up the DEPLOYED (stale) copies
        # and mask the change under test.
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
    yield types.SimpleNamespace(zp=zp, fr=fr)
    for name, prev in saved.items():
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev


# ── 1. the sold-gate ────────────────────────────────────────────────────────

def test_lane_is_in_the_sold_gate(engine):
    """The lane must be listed as internal-only, or sold traffic can buy it."""
    assert LANE in engine.fr.DOXED_PROVIDERS, (
        f"{LANE} is not in flat_router.DOXED_PROVIDERS — a sold (routstr) "
        f"request could be routed onto a ChatGPT subscription, which breaches "
        f"the OpenAI ToS and risks an account ban"
    )


@pytest.mark.parametrize("model", CATALOG)
def test_sold_caller_never_sees_the_lane(engine, model):
    """A sold candidate pool must not contain the lane, for ANY of its models."""
    names = [c.name for c in engine.fr.select_provider(model, caller_class="sold")]
    assert LANE not in names, (
        f"select_provider({model!r}, caller_class='sold') returned the "
        f"internal-only lane: {names}"
    )


@pytest.mark.parametrize("model", CATALOG)
def test_internal_caller_does_see_the_lane(engine, model):
    """The gate is inert for internal traffic — the lane's own capacity."""
    names = [c.name for c in engine.fr.select_provider(model, caller_class="internal")]
    assert LANE in names, (
        f"select_provider({model!r}, caller_class='internal') omitted the lane "
        f"— {names}"
    )


def test_sold_gate_is_not_vacuous(engine):
    """Positive control: a non-doxed lane MUST still reach a sold caller.

    Without this, a gate that rejected every lane would also pass the two tests
    above. `deepseek` is a clean per-token lane (never doxed, never internal
    only), so a sold request for the fleet workhorse model must keep it.
    """
    sold = [c.name for c in engine.fr.select_provider(
        NON_DOXED_MODEL, caller_class="sold")]
    assert sold, "sold candidate list is empty — the gate is rejecting everything"
    assert NON_DOXED_LANE in sold, (
        f"the sold-gate dropped the clean {NON_DOXED_LANE!r} lane: {sold}"
    )
    assert LANE not in sold


def test_doxed_lane_still_serves_internal_default(engine):
    """No caller_class argument (the default) is internal, not sold."""
    names = [c.name for c in engine.fr.select_provider("gpt-5.5")]
    assert LANE in names


# ── 2. candidacy + the candidate the walk actually dials ────────────────────

def test_lane_is_registered(engine):
    assert LANE in engine.fr.PROVIDER_MODELS, (
        f"{LANE} missing from PROVIDER_MODELS — the flat router can never make "
        f"it a candidate"
    )
    assert engine.fr.PROVIDER_MODELS[LANE], f"{LANE} advertises no models"


def test_lane_advertises_the_codex_catalog(engine):
    registered = engine.fr.PROVIDER_MODELS[LANE]
    missing = [m for m in CATALOG if m not in registered]
    assert not missing, f"{LANE} does not advertise {missing}"


def test_lane_registers_no_dead_slug(engine):
    """The Codex backend 400s these — they must never be lane entries."""
    registered = engine.fr.PROVIDER_MODELS[LANE]
    dead = [m for m in DEAD_SLUGS if m in registered]
    assert not dead, f"{LANE} registered dead Codex slugs: {dead}"


def test_catalog_is_disjoint_from_every_other_lane(engine):
    """The new catalog must not change any EXISTING routing decision."""
    overlaps = {
        other: sorted(engine.fr.PROVIDER_MODELS[LANE] & models)
        for other, models in engine.fr.PROVIDER_MODELS.items()
        if other != LANE
    }
    shared = {k: v for k, v in overlaps.items() if v}
    assert not shared, (
        f"{LANE} shares models with other lanes {shared} — registering it "
        f"would change their candidate lists"
    )


@pytest.mark.parametrize("model", CATALOG)
def test_lane_candidate_is_dialable(engine, model):
    """Presence is not enough: the candidate the walk picks up must carry a
    non-None dispatch_fn and the native model id."""
    cands = [c for c in engine.fr.select_provider(model) if c.name == LANE]
    assert cands, f"select_provider({model!r}) returned no {LANE} candidate"
    cand = cands[0]
    assert cand.dispatch_fn is not None, (
        f"{LANE} candidate for {model!r} has no dispatch_fn — it would win on "
        f"price and never dispatch"
    )
    assert cand.model == model, (
        f"{LANE} candidate model is {cand.model!r}, expected the native id "
        f"{model!r}"
    )


# ── 3. every other touch-point ──────────────────────────────────────────────

def test_tier_is_included_not_per_token(engine):
    """An unclassified lane defaults to per_token and is priced as PAYGO."""
    assert engine.fr.PROVIDER_TIER.get(LANE) == "included", (
        f"{LANE} tier is {engine.fr.PROVIDER_TIER.get(LANE)!r} — a "
        f"ChatGPT-subscription lane is the T4 included class"
    )


def test_seed_rate_is_present_and_small_positive(engine):
    """NEVER $0 (that wins every argmin) and never the 999.0 default miss."""
    seed = engine.fr._SEED_RATES.get(LANE)
    assert seed is not None, (
        f"{LANE} has no _SEED_RATES entry — _get_effective_cost() falls back "
        f"to 999.0 and the lane silently prices itself out of every comparison"
    )
    assert 0.0 < seed < 1.0, f"{LANE} seed rate {seed!r} is not a small positive"


def test_lane_is_a_flat_rate_provider(engine):
    """Subscription lanes have no balance to read; the funding check must skip."""
    assert LANE in engine.fr._FLAT_RATE_PROVIDERS, (
        f"{LANE} missing from _FLAT_RATE_PROVIDERS — the funding check in "
        f"_is_provider_healthy() would drop it for lacking a balance read"
    )


def test_every_registered_model_has_a_translation(engine):
    """A registered model with no translation entry is forwarded verbatim.

    That is the documented "registered but every dispatch fails" trap. The
    mapping is identity for this lane (the Codex backend takes the bare ids),
    but the block must exist and must cover the whole catalog.
    """
    mapping = engine.zp._PROVIDER_MODEL_NAMES.get(LANE)
    assert mapping, (
        f"zai_proxy._PROVIDER_MODEL_NAMES has no {LANE!r} block — a canonical "
        f"id would be forwarded verbatim"
    )
    untranslated = sorted(m for m in engine.fr.PROVIDER_MODELS[LANE] if m not in mapping)
    assert not untranslated, (
        f"{LANE} registers models with no dispatch translation: {untranslated}"
    )


@pytest.mark.parametrize("model", CATALOG)
def test_resolution_returns_the_native_id(engine, model):
    assert engine.fr._resolve_model_for_provider(LANE, model) == model


def test_dispatch_arm_is_the_codex_arm(engine):
    """A lane with no dedicated arm falls through to _dispatch_external."""
    fn = engine.fr._make_dispatch_fn(LANE)
    assert fn is not None, f"{LANE} has NO dispatch function"
    assert fn.__name__ == "_dispatch_codex", (
        f"{LANE} dispatches via {fn.__name__}, not its own _dispatch_codex arm "
        f"(_try_external_codex)"
    )


def test_external_arm_still_owns_the_external_lanes(engine):
    """Positive control for the arm above: the new branch must not swallow the
    pre-existing external lanes."""
    for other in ("deepseek", "routstr", "routstrd", "neuralwatt"):
        fn = engine.fr._make_dispatch_fn(other)
        assert fn is not None and fn.__name__ == "_dispatch_external", (
            f"{other} now dispatches via "
            f"{getattr(fn, '__name__', None)!r} — the new arm broke the "
            f"external lanes"
        )


def test_handler_entry_point_exists_and_fails_closed(engine):
    """The arm's target must exist on the deployed Handler, and must NOT
    fabricate a success while the Responses client is unimplemented."""
    handler_cls = engine.zp.Handler
    assert hasattr(handler_cls, "_try_external_codex"), (
        "zai_proxy.Handler has no _try_external_codex — the dispatch arm would "
        "raise AttributeError instead of failing over"
    )
    fn = engine.fr._make_dispatch_fn(LANE)
    buffer = bytearray()

    class _Stub:
        _try_external_codex = handler_cls._try_external_codex

    assert fn(_Stub(), b"{}", "gpt-5.3-codex", buffer, 0.0) is False, (
        "the codex entry point returned a truthy result without authenticating "
        "or sending anything — it must fail closed"
    )
    assert not buffer, "the entry point wrote a response body while failing"


def test_lane_is_not_advertised_on_the_public_model_list(engine):
    """An internal-only subscription lane is never ADVERTISED for sale.

    Design constraint (docs/designs/openai-codex-subscription-lane.md §"never
    advertised"): the lane has no per-token cost to resell and its upstream
    terms forbid resale, so it must not appear in the sell-facing model list.
    zai_proxy's ``/v1/models`` answers from its own hard-coded list rather than
    from ``PROVIDER_MODELS``; this is a source-level guard that keeps it that
    way (the failure message says what to do if the handler is refactored).
    """
    src = Path(engine.zp.__file__).read_text()
    marker = 'elif self.path == "/v1/models"'
    assert marker in src, (
        "the /v1/models handler moved — this guard needs updating before it can "
        "say anything about advertising"
    )
    block = src.split(marker, 1)[1].split("\n    def ", 1)[0]
    assert "_all_models" in block, (
        "/v1/models no longer builds an explicit model list — re-check that the "
        "lane is not advertised before trusting this guard"
    )
    leaked = [m for m in CATALOG if m in block]
    assert not leaked, (
        f"{LANE} models are advertised on the sell-facing /v1/models list: "
        f"{leaked} — an internal-only lane must stay unadvertised"
    )


def test_every_provider_models_key_is_tier_classified(engine):
    """Repo consistency, re-asserted here because this change adds a lane.

    Mirrors scripts/engine/test_time_aware_pricing.py::
    TestProviderTierRegistry::test_all_providers_classified.
    """
    unclassified = sorted(
        name for name in engine.fr.PROVIDER_MODELS
        if name not in engine.fr.PROVIDER_TIER
    )
    assert not unclassified, f"PROVIDER_MODELS lanes with no tier: {unclassified}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
