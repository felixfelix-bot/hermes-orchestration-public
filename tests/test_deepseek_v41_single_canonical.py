#!/usr/bin/env python3
"""DeepSeek **V4.1 Flash** must be the ONE DeepSeek-flash canonical.

Operator directive 2026-09-27 (verbatim):
  "please note that deepseek v4 flash and deepseek v4.1 flash are not the same.
   I want to make sure that we send our traffic through v4.1 flash, not through
   v4 flash. Please check if this mistake is wired in to our setup anywhere?"

DeepSeek V4 Flash and DeepSeek V4.1 Flash are DIFFERENT models. Before this
change the fleet carried TWO canonicals for the family:

  * ``deepseek/deepseek-flash``      = V4.1 Flash (the good one)
  * ``deepseek/deepseek-v4-flash``   = the older V4 (chutes
    ``deepseek-ai/DeepSeek-V4-Flash-0731-TEE``, ollama's now-retired
    ``deepseek-v4-flash:0731`` tag, neuralwatt ``deepseek-v4-flash``,
    openrouter ``deepseek/deepseek-v4-flash``, deepinfra
    ``deepseek-ai/DeepSeek-V4-Flash``, ppq/opencode_go/deepseek-direct).

Roughly 20% of DeepSeek-family volume went to the older/retired V4 endpoints.
This module pins the DESIRED END STATE: exactly ONE canonical,
``deepseek/deepseek-flash`` (V4.1 Flash); every legacy spelling ALIASES to it,
mirroring DeepSeek's own vendor behaviour (the legacy names are still accepted
upstream and are served with V4.1 Flash weights at Flash pricing).

Coverage:
  (a) every id referenced by ``model_tiers.yaml`` (candidates + fallback_model),
      ``model_benchmarks.yaml`` (keys), ``model_fallbacks.json`` (keys AND
      values) and ``review_family_priority.json`` (floor_extra) must RESOLVE to
      a canonical present in ``flat_router.PROVIDER_MODELS`` — alias-only ids
      are forbidden (they only work by accident);
  (b) no tier / benchmark / fallback / priority reference may route by default
      to the older V4 canonical — and no lane may register it at all;
  (c) the alias set maps EVERY legacy spelling to the single V4.1 canonical, and
      no lane's dispatch table targets a genuine older-V4 native name (including
      the retired ``deepseek-v4-flash:0731`` ollama tag).

Run: /usr/bin/python3 -m pytest tests/test_deepseek_v41_single_canonical.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state" / "fleet"
ENGINE = ROOT / "scripts" / "engine"

#: THE one canonical for the DeepSeek-flash family (DeepSeek V4.1 Flash).
CANONICAL = "deepseek/deepseek-flash"

#: Every spelling a client / cron job / profile has ever used for the family.
#: ALL of them must resolve to CANONICAL. ``deepseek-v4-flash`` and
#: ``deepseek/deepseek-v4-flash`` used to be their OWN canonical (the older V4).
LEGACY_SPELLINGS = (
    "deepseek-flash",
    "deepseek-v4.1-flash",
    "deepseek/deepseek-v4.1-flash",
    "deepseek-v4-flash",
    "deepseek/deepseek-v4-flash",
    "deepseek/v4-flash",
    "deepseek-v4-flash-0731",
    "deepseek-v4-flash:0731",   # RETIRED ollama tag (HTTP 410 on 2026-09-25)
)

#: The ollama tag DeepSeek/ollama RETIRED 2026-09-25 — never a dispatch target.
RETIRED_OLLAMA_TAG = "deepseek-v4-flash:0731"

#: Native upstream names that mean "the older V4 weights, not V4.1".
#: NOTE: chutes' ``deepseek-ai/DeepSeek-V4-Flash-0731-TEE`` is the deliberate
#: opt-in exception (see DISTINCT_CHUTES_OPTIN below) — nothing routes to it by
#: default, so it is checked separately rather than blanket-banned.
OLDER_V4_NATIVE_NAMES = frozenset({
    "deepseek/deepseek-v4-flash",     # openrouter / ppq
    "deepseek-v4-flash",              # neuralwatt / opencode_go / deepseek-direct
    "deepseek-ai/DeepSeek-V4-Flash",  # deepinfra
    RETIRED_OLLAMA_TAG,               # ollama (retired)
})

#: chutes' live slug is genuinely the older V4. Since the lane has NO other
#: model, dropping it silently would leave chutes model-less. It is therefore
#: kept under a DISTINCT opt-in id that nothing references by default.
DISTINCT_CHUTES_OPTIN = "deepseek/deepseek-v4-flash-0731-tee"
DISTINCT_CHUTES_SLUG = "deepseek-ai/DeepSeek-V4-Flash-0731-TEE"

#: ``zai_usage.db``-visible legacy ids we want the empty-rate window to cover.
LEGACY_LOGGED_NAMES = ("deepseek-v4-flash", "deepseek/deepseek-v4-flash",
                       "deepseek-v4-flash-0731")

_MOD_NAMES = ("zai_proxy", "flat_router")


# ── module loading (repo copies, not the deployed ~/.hermes/bot copies) ──────

def _load_repo_modules():
    """Load this repo's ``zai_proxy`` / ``flat_router``; return (zp, fr, saved).

    Restores ``sys.modules`` on teardown so this module's blast radius stays
    inside its own tests (mirrors
    ``scripts/engine/test_routstr_v41_lane_wiring.py``).
    """
    saved = {n: sys.modules.get(n) for n in _MOD_NAMES}
    mods: dict[str, types.ModuleType] = {}
    for name in _MOD_NAMES:
        for p in (str(ENGINE), str(ENGINE / "src")):
            if p not in sys.path:
                sys.path.insert(0, p)
        spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        for p in (str(ENGINE), str(ENGINE / "src")):
            sys.path.remove(p)
            sys.path.insert(0, p)
        mods[name] = mod
    return mods["zai_proxy"], mods["flat_router"], saved


@pytest.fixture(scope="module")
def engine():
    zp, fr, saved = _load_repo_modules()
    yield types.SimpleNamespace(zp=zp, fr=fr, canonical=CANONICAL)
    for name, prev in saved.items():
        if prev is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = prev


def _tiers() -> dict:
    return yaml.safe_load((STATE / "model_tiers.yaml").read_text())


def _benchmarks() -> dict:
    return yaml.safe_load((STATE / "model_benchmarks.yaml").read_text())


def _fallbacks() -> dict:
    return json.loads((STATE / "model_fallbacks.json").read_text())


def _priority() -> dict:
    return json.loads((STATE / "review_family_priority.json").read_text())


def _registered(fr) -> set[str]:
    """Union of every model id registered on any lane."""
    return {m for models in fr.PROVIDER_MODELS.values() for m in models}


def _flash_family(fr, model: str) -> bool:
    """True when *model* belongs to the DeepSeek-flash family under test.

    Either it IS the canonical, or a legacy spelling that canonicalizes to it.
    The deliberate chutes opt-in id is NOT part of this family.
    """
    return model == CANONICAL or fr.canonicalize_model(model) == CANONICAL


# ── (c) the alias set: every legacy spelling -> the ONE canonical ────────────

@pytest.mark.parametrize("spelling", LEGACY_SPELLINGS)
def test_every_legacy_spelling_aliases_to_the_canonical(engine, spelling):
    got = engine.fr.canonicalize_model(spelling)
    assert got == CANONICAL, (
        f"{spelling!r} canonicalizes to {got!r}, expected {CANONICAL!r} — the "
        f"fleet carries more than one DeepSeek-flash id again"
    )


def test_canonical_is_idempotent(engine):
    assert engine.fr.canonicalize_model(CANONICAL) == CANONICAL


@pytest.mark.parametrize("spelling", LEGACY_SPELLINGS)
def test_legacy_spellings_are_not_registered_as_canonicals(engine, spelling):
    """A legacy spelling must be an ALIAS, never a lane-registered canonical."""
    if spelling == CANONICAL:
        return
    for lane, models in engine.fr.PROVIDER_MODELS.items():
        assert spelling not in models, (
            f"{lane} registers {spelling!r} as its own model — it must alias to "
            f"{CANONICAL!r} instead"
        )


def test_exactly_one_flash_canonical_is_well_served(engine):
    lanes = sorted(l for l, ms in engine.fr.PROVIDER_MODELS.items()
                   if CANONICAL in ms)
    assert len(lanes) >= 3, (
        f"only {lanes} serve {CANONICAL!r} — the fleet workhorse model must "
        f"compete across lanes"
    )


# ── (b) no lane registers / dispatches the older V4 by default ───────────────

def test_no_lane_registers_the_older_v4_flash(engine):
    offenders = {lane: sorted(m for m in models
                              if engine.fr.canonicalize_model(m) == CANONICAL
                              and m != CANONICAL)
                 for lane, models in engine.fr.PROVIDER_MODELS.items()}
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, (
        "lanes register a legacy DeepSeek-flash spelling as their own model "
        f"(no alias-only ids allowed): {offenders}"
    )


def test_no_lane_dispatch_target_is_an_older_v4_native_name(engine):
    bad = []
    for lane, mapping in engine.zp._PROVIDER_MODEL_NAMES.items():
        for canon, native in mapping.items():
            if str(native) in OLDER_V4_NATIVE_NAMES:
                bad.append((lane, canon, native))
    assert not bad, (
        "lanes still dispatch to genuine older-V4 upstream models for a "
        f"DeepSeek-flash id: {bad}"
    )


def test_retired_ollama_tag_is_not_any_dispatch_target(engine):
    bad = [(lane, canon, native)
           for lane, mapping in engine.zp._PROVIDER_MODEL_NAMES.items()
           for canon, native in mapping.items()
           if native == RETIRED_OLLAMA_TAG]
    assert not bad, f"retired ollama tag still a dispatch target: {bad}"


def test_every_flash_dispatch_target_is_v41(engine):
    """Whatever spelling arrives, the lane must send a V4.1 native name.

    ``deepseek`` (Direct) is the documented exception: its bare V4.1 id is
    ``deepseek-flash`` — the vendor accepts the legacy name upstream and serves
    it with V4.1 weights. ``chutes`` is the deliberate older-V4 opt-in lane and
    may only carry its DISTINCT opt-in id.
    """
    for lane, mapping in engine.zp._PROVIDER_MODEL_NAMES.items():
        for canon, native in mapping.items():
            if engine.fr.canonicalize_model(canon) != CANONICAL:
                continue
            if lane == "chutes":
                assert canon == DISTINCT_CHUTES_OPTIN, (
                    f"chutes maps {canon!r} -> {native!r}; only "
                    f"{DISTINCT_CHUTES_OPTIN!r} may reach the older V4 weights"
                )
                continue
            if lane == "deepseek":
                assert native == "deepseek-flash", (
                    f"deepseek-direct maps {CANONICAL!r} to {native!r}, expected "
                    f"'deepseek-flash' (its V4.1 bare id)"
                )
                continue
            assert "4.1" in str(native).lower(), (
                f"{lane} maps {canon!r} -> {native!r}: not a V4.1 native name"
            )


def test_chutes_older_v4_is_a_distinct_optin_id_only(engine):
    """chutes' genuinely-V4 TEE slug stays reachable ONLY by its own distinct id.

    The lane lists exactly one model, so a silent drop would leave it
    model-less. It is kept under a distinct opt-in id (NOT a legacy spelling of
    the canonical) that nothing references by default.
    """
    chutes = engine.fr.PROVIDER_MODELS.get("chutes") or set()
    assert DISTINCT_CHUTES_OPTIN in chutes, (
        "chutes must keep its older-V4 slug registered under the distinct "
        f"opt-in id {DISTINCT_CHUTES_OPTIN!r} (dropping it leaves the lane "
        "model-less)"
    )
    assert engine.fr.canonicalize_model(DISTINCT_CHUTES_OPTIN) == DISTINCT_CHUTES_OPTIN, (
        f"{DISTINCT_CHUTES_OPTIN!r} must NOT be an alias of the V4.1 canonical — "
        "it is a deliberately separate, opt-in-only model"
    )
    assert engine.zp._PROVIDER_MODEL_NAMES["chutes"][DISTINCT_CHUTES_OPTIN] == \
        DISTINCT_CHUTES_SLUG

    refs = [spelling for spelling in LEGACY_SPELLINGS
            if engine.fr.canonicalize_model(spelling) == DISTINCT_CHUTES_OPTIN]
    assert not refs, f"the opt-in chutes id is reachable via {refs}"

    # …and NO *routing* field mentions it. Checked structurally (not by a text
    # grep) because model_benchmarks.yaml legitimately carries a capability row
    # for it — a benchmark row is provenance/capability DATA, and only a tier
    # candidate list / fallback_model / fallback chain / reviewer pin actually
    # causes routing. (A regression that added it to any routing field below
    # still fails.)
    routes = []
    for tier, spec in ((_tiers().get("tiers")) or {}).items():
        if DISTINCT_CHUTES_OPTIN in (spec.get("candidates") or []):
            routes.append(f"model_tiers.yaml:{tier}.candidates")
        if spec.get("fallback_model") == DISTINCT_CHUTES_OPTIN:
            routes.append(f"model_tiers.yaml:{tier}.fallback_model")
    for key, values in _fallbacks().items():
        if key == DISTINCT_CHUTES_OPTIN or DISTINCT_CHUTES_OPTIN in values:
            routes.append(f"model_fallbacks.json:{key}")
    prio = _priority()
    if DISTINCT_CHUTES_OPTIN in (prio.get("floor_extra") or []):
        routes.append("review_family_priority.json:floor_extra")
    for row in prio.get("profiles") or []:
        if row.get("model") == DISTINCT_CHUTES_OPTIN:
            routes.append(f"review_family_priority.json:{row.get('profile')}")
    for key, values in engine.zp._DEFAULT_MODEL_FALLBACKS.items():
        if DISTINCT_CHUTES_OPTIN in values:
            routes.append(f"_DEFAULT_MODEL_FALLBACKS[{key}]")
    # Profile pins: the repo mirror of the manager profile (config-as-code).
    mirror = ROOT / "state" / "manager" / "config.sanitized.yaml"
    if mirror.exists():
        for line in mirror.read_text().splitlines():
            stripped = line.strip()
            if stripped.startswith("model:") and stripped.endswith(DISTINCT_CHUTES_OPTIN):
                routes.append(f"state/manager/config.sanitized.yaml:{stripped}")
    assert not routes, (
        f"default routing reaches {DISTINCT_CHUTES_OPTIN!r} via {routes} — the "
        f"older V4 must be opt-in only"
    )


# ── (a) tier / benchmark / fallback / priority references resolve to canonicals

def test_benchmarks_use_canonical_keys(engine):
    """Benchmark keys must be canonical, and DeepSeek-flash keys registered.

    The alias-only check is GLOBAL (an alias-only key resolves only by accident
    via ``MODEL_ALIASES``). The registration check is scoped to the DeepSeek
    flash family on purpose: ``model_benchmarks.yaml`` already carries two
    PRE-EXISTING unregistered rows (``glm-4.5-flash``, ``qwen3.5:397b`` — both
    retired from ``PROVIDER_MODELS`` by other catalog-drift work). Those are
    out of this change's scope and are reported, not laundered into a baseline.
    """
    reg = _registered(engine.fr)
    keys = list((_benchmarks().get("models") or {}).keys())
    alias_only = [k for k in keys if engine.fr.canonicalize_model(k) != k]
    assert not alias_only, (
        "model_benchmarks.yaml keys are alias-only (they work only by "
        f"accident): {alias_only}"
    )
    family_missing = [k for k in keys
                      if _flash_family(engine.fr, k) and k not in reg]
    assert not family_missing, (
        f"DeepSeek-flash benchmark keys not registered on any lane: {family_missing}"
    )


def test_benchmark_canonical_row_covers_legacy_logged_names(engine):
    """The V4.1 row's ``reported_as`` must cover the ids we logged historically.

    ``flat_router._model_empty_rate`` windows over ``[model] + reported_as``, so
    a legacy id logged for weeks would otherwise hide a sick model.
    """
    row = (_benchmarks().get("models") or {}).get(CANONICAL) or {}
    reported = set(row.get("reported_as") or [])
    missing = [n for n in LEGACY_LOGGED_NAMES if n not in reported]
    assert not missing, (
        f"{CANONICAL} reported_as is missing legacy logged names {missing} — "
        f"the empty-rate window would not see them"
    )


def test_tier_references_resolve_to_registered_canonicals(engine):
    cfg = _tiers()
    tiers = cfg.get("tiers") or {}
    reg = _registered(engine.fr)
    bad_alias_only, bad_missing = [], []
    for name, spec in tiers.items():
        refs = list(spec.get("candidates") or [])
        if spec.get("fallback_model"):
            refs.append(spec["fallback_model"])
        for ref in refs:
            if engine.fr.canonicalize_model(ref) != ref:
                bad_alias_only.append((name, ref))
            # Registration is enforced for the DeepSeek flash family only:
            # ``tier/review-qwen`` references ``qwen3.5:397b``, a PRE-EXISTING
            # unregistered id (dropped from PROVIDER_MODELS by the 2026-09-25
            # ollama catalog-drift work while the tier kept listing it). That
            # half-dead Qwen tier is out of scope here and is reported, not
            # silently accepted.
            if _flash_family(engine.fr, ref) and ref not in reg:
                bad_missing.append((name, ref))
    assert not bad_alias_only, (
        "tier candidates/fallback_model are alias-only ids (latent trap — they "
        f"resolve only via MODEL_ALIASES): {bad_alias_only}"
    )
    assert not bad_missing, f"tier references not in PROVIDER_MODELS: {bad_missing}"


def test_tier_fallbacks_are_the_v41_canonical_not_the_older_v4(engine):
    tiers = (_tiers().get("tiers") or {})
    offenders = {n: s.get("fallback_model") for n, s in tiers.items()
                 if engine.fr.canonicalize_model(s.get("fallback_model") or "")
                 == CANONICAL and s.get("fallback_model") != CANONICAL}
    assert not offenders, (
        f"tier fallback_model uses a legacy spelling of the canonical: {offenders}"
    )


def test_fallbacks_map_keys_and_values_resolve_to_canonicals(engine):
    reg = _registered(engine.fr)
    fb = _fallbacks()
    bad_alias_only, bad_missing, self_ref = [], [], []
    for key, values in fb.items():
        if engine.fr.canonicalize_model(key) != key:
            bad_alias_only.append(("key", key))
        if key not in reg:
            bad_missing.append(("key", key))
        for v in values:
            if engine.fr.canonicalize_model(v) != v:
                bad_alias_only.append((key, v))
            if v not in reg:
                bad_missing.append((key, v))
            if engine.fr.canonicalize_model(v) == engine.fr.canonicalize_model(key):
                self_ref.append((key, v))
    assert not bad_alias_only, (
        f"model_fallbacks.json carries alias-only ids: {bad_alias_only}")
    assert not bad_missing, (
        f"model_fallbacks.json references unregistered ids: {bad_missing}")
    assert not self_ref, (
        "model_fallbacks.json has a self-referential fallback (the legacy id "
        f"now aliases back to the primary — a no-op rung): {self_ref}"
    )


def test_fallback_chains_have_no_self_reference(engine):
    """Built-in default fallbacks must not name the primary's own alias."""
    for key, values in engine.zp._DEFAULT_MODEL_FALLBACKS.items():
        for v in values:
            assert engine.fr.canonicalize_model(v) != engine.fr.canonicalize_model(key), (
                f"_DEFAULT_MODEL_FALLBACKS[{key!r}] contains {v!r}, which now "
                f"aliases back to the primary — a no-op rung"
            )


def test_review_priority_floor_extra_resolves_to_canonicals(engine):
    reg = _registered(engine.fr)
    extra = _priority().get("floor_extra") or []
    bad_alias_only = [m for m in extra if engine.fr.canonicalize_model(m) != m]
    bad_missing = [m for m in extra if m not in reg]
    assert not bad_alias_only, (
        f"review_family_priority.json floor_extra has alias-only ids: {bad_alias_only}")
    assert not bad_missing, (
        f"review_family_priority.json floor_extra has unregistered ids: {bad_missing}")


def test_worker_fallback_model_is_the_canonical(engine):
    assert engine.zp.WORKER_FALLBACK_MODEL == CANONICAL, (
        f"WORKER_FALLBACK_MODEL is {engine.zp.WORKER_FALLBACK_MODEL!r}")


# ── (d) the health probe must not canary on the older V4 / the retired tag ───

def _probe_providers() -> dict:
    """``provider_probe.PROVIDERS`` without importing the module's side effects."""
    src = (ROOT / "scripts" / "fleet" / "provider_probe.py").read_text()
    ns: dict = {}
    start = src.index("PROVIDERS: dict[str, tuple[str, list[str], str]] = {")
    end = src.index("\n}\n", start) + 3
    exec(src[start:end], ns)  # noqa: S102 — test-local, reads our own repo file
    return ns["PROVIDERS"]


def test_health_probe_never_canaries_the_retired_ollama_tag():
    """A canary on the retired tag marks every ollama lane unhealthy.

    Verified live 2026-09-27: POST ollama.com/v1/chat/completions with
    ``deepseek-v4-flash:0731`` → HTTP 410 "was retired at 2026-09-25". The probe
    records ``ok = 0 < deep_http < 400``, so after ``FAIL_TH`` deep ticks the
    lane is written unhealthy and the router prices it to +inf — silently
    removing the fleet's largest free V4.1 capacity.
    """
    offenders = {
        prov: model
        for prov, (_base, _keys, model) in _probe_providers().items()
        if model == RETIRED_OLLAMA_TAG
    }
    assert not offenders, (
        f"provider_probe canaries on the RETIRED ollama tag: {offenders}"
    )


def test_health_probe_v41_lanes_probe_the_v41_model():
    """ollama/neuralwatt/openrouter/deepinfra/deepseek probes must use V4.1 ids.

    ``chutes`` is exempt: its only slug is the older V4 (nothing routes there by
    default). ``ppq``/``opencode_go`` are out of the family and probe a model the
    router still routes to them.
    """
    providers = _probe_providers()
    expectation = {
        "ollama_cloud": "deepseek-v4.1-flash",
        # oc2/oc4 are ollama FREE-plan accounts: premium ids (incl. V4.1
        # Flash) answer 402, so their health canary must probe an id they own.
        # gemma4:31b is the live-probed 200 free-tier model (t_5bb4fe41).
        "ollama_cloud_2": "gemma4:31b",
        "ollama_cloud_4": "gemma4:31b",
        "neuralwatt": "deepseek-v4.1-flash",
        "openrouter": "deepseek/deepseek-v4.1-flash",
        "deepinfra": "deepseek-ai/DeepSeek-V4.1-Flash",
        "deepseek": "deepseek-flash",
    }
    bad = {prov: providers[prov][2] for prov, want in expectation.items()
           if providers.get(prov, (None, None, None))[2] != want}
    assert not bad, f"probe canaries not on V4.1 ids: {bad}"


def test_health_probe_has_no_older_v4_canary_outside_the_optin_lane():
    """No probe may canary on an older-V4 slug except chutes' opt-in slug."""
    bad = {}
    for prov, (_base, _keys, model) in _probe_providers().items():
        if prov == "chutes":
            assert model == DISTINCT_CHUTES_SLUG, (
                f"chutes canary is {model!r}, expected its only slug {DISTINCT_CHUTES_SLUG!r}"
            )
            continue
        if model in OLDER_V4_NATIVE_NAMES:
            bad[prov] = model
    assert not bad, f"probe canaries still on older-V4 slugs: {bad}"


# ── 1017: a DISTINCT newer snapshot, not a second spelling of V4.1 Flash ────

DS_1017 = "deepseek/deepseek-v4.1-flash-1017"
DS_1017_SPELLINGS = ("deepseek-v4.1-flash-1017",
                     "deepseek/deepseek-v4.1-flash-1017")


def test_1017_is_a_distinct_registered_canonical(engine):
    assert DS_1017 != CANONICAL
    assert engine.fr.canonicalize_model(DS_1017) == DS_1017
    assert DS_1017 in _registered(engine.fr), (
        "1017 must be registered on a lane; it is the new primary candidate"
    )


@pytest.mark.parametrize("spelling", DS_1017_SPELLINGS)
def test_1017_spellings_alias_to_1017_not_flash(engine, spelling):
    assert engine.fr.canonicalize_model(spelling) == DS_1017
    assert engine.fr.canonicalize_model(spelling) != CANONICAL, (
        "1017 is a newer weights snapshot; aliasing it to the base V4.1 Flash "
        "would silently serve the wrong model"
    )


def test_1017_openrouter_dispatch_target_is_the_1017_slug(engine):
    native = engine.zp._PROVIDER_MODEL_NAMES.get("openrouter", {}).get(DS_1017)
    assert native == DS_1017, (
        f"openrouter maps {DS_1017!r} -> {native!r}; expected its own native slug"
    )


def test_1017_is_primary_and_flash_is_still_the_fallback(engine):
    tiers = _tiers().get("tiers") or {}
    primary_tiers = (
        "tier/manager-min", "tier/manager-premium", "tier/coding-worker",
        "tier/consultant", "tier/delegation",
    )
    for name in primary_tiers:
        cands = tiers[name].get("candidates") or []
        assert DS_1017 in cands, f"{name} does not list 1017"
        assert cands.index(DS_1017) < cands.index(CANONICAL), (
            f"{name} must order 1017 before the base V4.1 Flash"
        )
        assert tiers[name].get("fallback_model") == CANONICAL, (
            f"{name} fallback must stay {CANONICAL!r} (1017 is primary, flash "
            "is the outage fallback)"
        )


def test_1017_has_a_benchmark_row(engine):
    rows = _benchmarks().get("models") or {}
    assert DS_1017 in rows, "1017 needs its own measured benchmark row"
    row = rows[DS_1017]
    assert row.get("context_window", 0) >= 1048576
    assert row.get("evidence"), "benchmark rows require provenance"


# ── 1214: distinct primary snapshot, 1017 retained as fallback ──────────────

DS_1214 = "deepseek/deepseek-v4.1-flash-1214"
DS_1214_SPELLINGS = ("deepseek-v4.1-flash-1214",
                     "deepseek/deepseek-v4.1-flash-1214")


def test_1214_is_a_distinct_registered_canonical(engine):
    assert DS_1214 not in (CANONICAL, DS_1017)
    assert engine.fr.canonicalize_model(DS_1214) == DS_1214
    assert DS_1214 in _registered(engine.fr), (
        "1214 must be registered on at least one lane (Ollama Cloud live)"
    )


@pytest.mark.parametrize("spelling", DS_1214_SPELLINGS)
def test_1214_spellings_alias_to_1214_not_1017_or_flash(engine, spelling):
    assert engine.fr.canonicalize_model(spelling) == DS_1214
    assert engine.fr.canonicalize_model(spelling) not in (DS_1017, CANONICAL)


@pytest.mark.parametrize("lane,expected", [
    ("openrouter", DS_1214),
    ("deepinfra", "deepseek-ai/DeepSeek-V4.1-Flash-1214"),
    ("ppq", DS_1214),
    ("deepseek", "deepseek-flash"),  # vendor alias now routes to 1214
    ("ollama_cloud", "deepseek-v4.1-flash:1214-cloud"),
])
def test_1214_dispatch_target_is_its_own_native_id(engine, lane, expected):
    native = engine.zp._PROVIDER_MODEL_NAMES.get(lane, {}).get(DS_1214)
    assert native == expected, (
        f"{lane} maps {DS_1214!r} -> {native!r}; expected {expected!r}"
    )


def test_1017_ollama_dispatch_uses_its_own_dated_tag(engine):
    native = engine.zp._PROVIDER_MODEL_NAMES.get("ollama_cloud", {}).get(DS_1017)
    assert native == "deepseek-v4.1-flash:1017-cloud"
    assert DS_1017 in engine.fr.PROVIDER_MODELS["ollama_cloud"]


def test_1214_is_advertised_in_v1_models(engine):
    ids = [row[0] for row in engine.zp.ADVERTISED_MODELS]
    assert DS_1214 in ids, "/v1/models must advertise 1214 once declared"
    assert engine.zp.MODEL_POOL.get(DS_1214) == "ollama_cloud"


@pytest.mark.parametrize("primary", [DS_1214, DS_1017])
def test_dated_snapshot_does_not_class_fallback_to_sibling(engine, monkeypatch, primary):
    """Explicit 1214 must never be silently served as 1017 (or vice versa)."""
    monkeypatch.setattr(engine.zp, "_load_model_fallbacks", lambda: {})
    monkeypatch.setattr(engine.fr, "model_is_staged", lambda m: False)
    monkeypatch.setattr(engine.fr, "class_fallback_models",
                        lambda *a, **k: [DS_1017 if primary == DS_1214 else DS_1214])
    monkeypatch.setattr(engine.fr, "select_provider",
                        lambda model=None, **k: [types.SimpleNamespace(
                            name="zai", model=model, effective_cost=0.5)])
    fb, cands = engine.zp._resolve_fallback_model(primary, "internal")
    assert fb is None and cands == [], (
        f"explicit {primary} silently fell back to {fb}")


def test_1214_declared_on_deepseek_direct_lane(engine):
    assert DS_1214 in engine.fr.PROVIDER_MODELS["deepseek"]
    assert DS_1017 not in engine.fr.PROVIDER_MODELS["deepseek"]


def test_1214_primary_1017_second_workhorse_not_a_tier_candidate(engine):
    tiers = _tiers().get("tiers") or {}
    primary_tiers = (
        "tier/manager-min", "tier/manager-premium", "tier/worker-heavy",
        "tier/coding-worker", "tier/consultant", "tier/delegation",
    )
    for name in primary_tiers:
        cands = tiers[name].get("candidates") or []
        assert DS_1214 in cands, f"{name} does not list 1214"
        assert cands.index(DS_1214) < cands.index(DS_1017), (
            f"{name} must order 1214 before 1017")
        assert cands.index(DS_1017) < cands.index(CANONICAL), (
            f"{name} must retain 1017 before the base flash fallback")
        assert "hermes/workhorse" not in cands, (
            f"{name} still lists generic hermes/workhorse and would shadow 1214")
        assert tiers[name].get("fallback_model") == CANONICAL


def test_1214_has_benchmark_row_and_supersedes_1017(engine):
    rows = _benchmarks().get("models") or {}
    assert DS_1214 in rows, "1214 needs its own measured benchmark row"
    row = rows[DS_1214]
    assert row.get("context_window", 0) >= 1048576
    assert row.get("evidence"), "benchmark rows require provenance"
    supersedes = row.get("supersedes") or []
    assert DS_1017 in supersedes, (
        "1214 must declare supersedes: [1017] for Kev dominance")
    assert CANONICAL in supersedes, (
        "1214 must also supersede the generic unversioned flash alias when "
        "it is deliverable at near-equal cost")
    assert str(row.get("measured")) == "2026-12-15"
    # 1017 remains measured and untouched as a distinct fallback row.
    assert DS_1017 in rows and rows[DS_1017].get("evidence")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
