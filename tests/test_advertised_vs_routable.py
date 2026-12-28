#!/usr/bin/env python3
"""Pin the advertised-vs-routable contract (t_a8866a04).

DEFECT (measured 2026-10-02): ``GET /v1/models`` advertised ids that NO lane in
``PROVIDER_MODELS`` declares (``glm-4.5-flash``, ``glm-4.5-air``,
``kimi-k3:cloud``, ``minimax-m3:cloud``). A request naming one of them returned a
PERMANENT failure — no retry can help, because it is a CONFIG fault, not
exhaustion::

    503 {"error":"no lane declares this model (flat router)",
         "no_candidate_lane":true,"candidates_considered":[],"candidates_tried":[]}

The fix is an alias + an enforced routability filter, NOT a hand-curated list:

  * ``flat_router.MODEL_ALIASES`` resolves each phantom client id to a DECLARED
    canonical (``glm-4.5-flash`` -> ``glm-5.3-flash``, ``glm-4.5-air`` ->
    ``glm-5.2``, ``kimi-k3:cloud`` -> ``kimi-k3``, ``minimax-m3:cloud`` ->
    ``minimax-m3``), so existing callers keep working;
  * ``flat_router.is_model_routable()`` is the single routability predicate
    (>=1 lane declares the canonical form);
  * ``zai_proxy``'s own advertised catalogue / tier / task maps name only
    declared models;
  * ``registry-audit.py`` fails loudly on any advertised-but-undeclared id.

These tests are the ratchet: they must fail if a phantom is advertised again or
named by an internal default.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ENGINE = REPO / "scripts" / "engine"
for _p in (str(ENGINE), str(ENGINE / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

AUDIT = (REPO / "state" / "manager" / "skills" / "devops"
         / "flat-router-architecture" / "scripts" / "registry-audit.py")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


fr = _load("flat_router_advertised_contract", ENGINE / "flat_router.py")

# phantom client id -> the DECLARED canonical successor it must resolve to
PHANTOM_ALIASES = {
    "glm-4.5-flash":    "glm-5.3-flash",
    "glm-4.5-air":      "glm-5.2",
    "glm-4.6-flash":    "glm-5.3-flash",
    "kimi-k3:cloud":    "kimi-k3",
    "minimax-m3:cloud": "minimax-m3",
}


# ── 1. the alias contract ───────────────────────────────────────────────────

def test_phantom_ids_alias_to_declared_canonicals():
    for phantom, canon in PHANTOM_ALIASES.items():
        assert fr.canonicalize_model(phantom) == canon, (
            f"{phantom} must alias to {canon}, got "
            f"{fr.canonicalize_model(phantom)!r}")
        assert canon in fr.declared_models(), (
            f"alias target {canon} is not declared by any lane")
        assert fr.is_model_routable(phantom), (
            f"{phantom} still does not resolve to a declared model "
            f"(permanent 503 for a client that names it)")


def test_no_phantom_id_is_declared_directly():
    """The phantoms must stay OUT of PROVIDER_MODELS — the alias is the fix."""
    declared = fr.declared_models()
    for phantom in PHANTOM_ALIASES:
        assert phantom not in declared, (
            f"{phantom} must not be declared directly in PROVIDER_MODELS")


def test_unknown_model_is_not_routable():
    assert fr.is_model_routable("definitely-not-a-model-xyz") is False
    assert fr.is_model_routable("") is False
    assert fr.is_model_routable(None) is False


# ── 2. the proxy's advertised catalogue + internal default maps ─────────────

def test_advertised_catalogue_ids_are_all_routable():
    zp = _load("zai_proxy_advertised_contract", ENGINE / "zai_proxy.py")
    declared = fr.declared_models()
    bad = [mid for mid, _owner, _ctx in zp.ADVERTISED_MODELS
           if fr.canonicalize_model(mid) not in declared]
    assert bad == [], f"advertised but no lane declares: {bad}"


def test_proxy_tier_and_task_maps_name_only_declared_models():
    zp = _load("zai_proxy_advertised_contract2", ENGINE / "zai_proxy.py")
    declared = fr.declared_models()
    offenders = []
    for tier, model in zp.MODEL_TIER_MAP.items():
        if fr.canonicalize_model(model) not in declared:
            offenders.append(f"MODEL_TIER_MAP[{tier!r}]={model!r}")
    for task, rungs in zp.TASK_TYPE_MODELS.items():
        for rung, model in rungs.items():
            if fr.canonicalize_model(model) not in declared:
                offenders.append(f"TASK_TYPE_MODELS[{task!r}][{rung!r}]={model!r}")
    assert offenders == [], f"internal maps name undeclared models: {offenders}"


# ── 3. the audit ratchet ────────────────────────────────────────────────────

def test_audit_flags_a_synthetic_phantom_advertised_id():
    audit = _load("registry_audit_advertised_contract", AUDIT)
    ids = ["glm-5.2", "kimi-k3", "deepseek/deepseek-v4-flash",
           "phantom-model-zzz"]
    assert audit.advertised_offenders(fr, ids) == ["phantom-model-zzz"]


def test_audit_flags_an_undeclared_task_map_literal():
    audit = _load("registry_audit_advertised_contract2", AUDIT)
    bad = audit.task_map_offenders(fr, {
        "MODEL_TIER_MAP": {"flash": "glm-5.3-flash", "x": "not-a-real-model"},
        "TASK_TYPE_MODELS": {"coding": {"high": "glm-5.3", "low": "glm-5.3-flash"}},
    })
    assert bad == ["MODEL_TIER_MAP['x']='not-a-real-model'"]


def test_audit_passes_the_real_engine_maps():
    zp = _load("zai_proxy_advertised_contract3", ENGINE / "zai_proxy.py")
    audit = _load("registry_audit_advertised_contract3", AUDIT)
    assert audit.task_map_offenders(fr, {
        "MODEL_TIER_MAP": zp.MODEL_TIER_MAP,
        "TASK_TYPE_MODELS": zp.TASK_TYPE_MODELS,
    }) == []


def test_tier_candidates_are_all_declared():
    yaml_path = REPO / "state" / "fleet" / "model_tiers.yaml"
    audit = _load("registry_audit_advertised_contract4", AUDIT)
    assert audit.tier_offenders(fr, yaml_path) == []


# ── 4. the end-to-end proof: a phantom id gets a REAL lane ──────────────────

def test_each_phantom_alias_resolves_to_a_real_lane():
    """select_provider(phantom) must yield >= 1 REAL lane.

    The ``fallback`` candidate is a SENTINEL (built so the caller can send a
    503), not a lane — filtering it out is mandatory or every phantom looks
    routable and the inventory lies.
    """
    for phantom in PHANTOM_ALIASES:
        cands = [c for c in (fr.select_provider(phantom) or [])
                 if (getattr(c, "name", None) or "") != "fallback"]
        assert cands, (
            f"{phantom} resolves to zero real lanes — a client that picks it "
            f"from /v1/models gets a permanent 503")


# ── 5. the dispatch gate's OWN default/task-type maps (round-2 review) ───────
# /v1/dispatch_gate recommends a model to the kanban dispatcher from
# dispatch_gate.TASK_PROFILES / DEFAULT_MODEL_FALLBACKS; the quota-pressure arm
# rewrites to dispatch_gate.FLASH_DOWNGRADE_MODEL. Those internal defaults must
# name CANONICAL DECLARED ids — not ids that only work because a client-facing
# alias happens to exist. An internal default that names an undeclared model is
# the same permanent-503 class as an advertised phantom.

def _load_dispatch_gate():
    return _load("dispatch_gate_advertised_contract",
                 ENGINE / "src" / "dispatch_gate.py")


def test_dispatch_gate_task_profiles_name_only_declared_models():
    dg = _load_dispatch_gate()
    declared = fr.declared_models()
    off = [f"TASK_PROFILES[{k!r}]={v['model']!r}"
           for k, v in dg.TASK_PROFILES.items() if v["model"] not in declared]
    assert off == [], f"dispatch-gate profiles name undeclared models: {off}"


def test_dispatch_gate_provider_keys_and_fallbacks_are_declared():
    dg = _load_dispatch_gate()
    declared = fr.declared_models()
    bad_keys = [k for k in dg.MODEL_PROVIDERS if k not in declared]
    bad_fb = [m for m in dg.DEFAULT_MODEL_FALLBACKS if m not in declared]
    assert bad_keys == [], f"MODEL_PROVIDERS keys undeclared: {bad_keys}"
    assert bad_fb == [], f"DEFAULT_MODEL_FALLBACKS undeclared: {bad_fb}"


def test_dispatch_gate_flash_downgrade_model_is_declared():
    dg = _load_dispatch_gate()
    assert dg.FLASH_DOWNGRADE_MODEL in fr.declared_models(), (
        "the quota-pressure flash downgrade rewrites requests to "
        "FLASH_DOWNGRADE_MODEL; an undeclared value is a permanent 503")


def test_audit_covers_the_dispatch_gate_maps():
    dg = _load_dispatch_gate()
    audit = _load("registry_audit_dispatch_contract", AUDIT)
    assert audit.dispatch_gate_offenders(fr, dg) == []


def test_audit_flags_a_phantom_dispatch_gate_literal():
    audit = _load("registry_audit_dispatch_contract2", AUDIT)

    class FakeDG:
        TASK_PROFILES = {"simple": {"model": "glm-4.5-flash"}}
        MODEL_PROVIDERS = {"glm-5.2": ("ours", "friend")}
        DEFAULT_MODEL_FALLBACKS = ("glm-5.3-flash",)
        FLASH_DOWNGRADE_MODEL = "glm-5.3-flash"

    bad = audit.dispatch_gate_offenders(fr, FakeDG)
    assert bad, "audit must flag a phantom in the dispatch-gate maps"
    assert any("glm-4.5-flash" in b for b in bad), bad
