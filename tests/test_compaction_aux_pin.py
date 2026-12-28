#!/usr/bin/env python3
"""WS4: the compression summarizer must be explicit, large enough, and fail loud."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROXY = "http://127.0.0.1:9099"


def _load(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text()) or {}


def _aux(cfg: dict) -> dict:
    return ((cfg.get("auxiliary") or {}).get("compression") or {})


def _providers() -> dict:
    """Parse flat_router.PROVIDER_MODELS without importing it (heavy side effects)."""
    import ast
    tree = ast.parse((ROOT / "scripts" / "engine" / "flat_router.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.target.id == "PROVIDER_MODELS":
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "PROVIDER_MODELS"
                for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("PROVIDER_MODELS not found")


def test_manager_aux_compression_is_explicit_and_fits():
    cfg = _load("config/desired/manager/config.yaml")
    comp = cfg.get("compression") or {}
    aux = _aux(cfg)

    assert comp.get("abort_on_summary_failure") is True
    assert int(comp.get("threshold_tokens") or 0) == 500000
    assert int((cfg.get("model") or {}).get("context_length") or 0) >= 1_000_000

    # 2026-12-24: concrete model pins replaced by benchmark-floor aux tier.
    assert aux.get("model") == "tier/compression-1m"
    assert str(aux.get("model")).startswith("tier/")
    assert aux.get("provider") == "zai", (
        "provider:auto resolves the deepseek/ prefix to the direct vendor and "
        "bypasses the router; pin the local router provider")
    assert aux.get("base_url") == PROXY
    assert int(aux.get("timeout") or 0) >= 300
    assert int(aux.get("context_length") or 0) >= int(comp.get("threshold_tokens") or 0)
    chain = aux.get("fallback_chain") or []
    assert not any("qwen2.5-coder" in str(item.get("model")) for item in chain)
    assert not any("v4-pro" in str(item.get("model")) for item in chain)


def test_compression_tier_is_benchmark_floored_and_fail_closed():
    tiers = _load("state/fleet/model_tiers.yaml")["tiers"]
    comp_tier = tiers["tier/compression-1m"]
    assert comp_tier.get("min_context") == 1000000
    assert comp_tier.get("min_reasoning") == "solid"
    assert comp_tier.get("max_cost_per_m") == 0.20
    assert comp_tier.get("fallback_policy") == "fail_closed"
    bench = _load("state/fleet/model_benchmarks.yaml")["models"]
    for model in comp_tier["candidates"]:
        assert int(bench[model].get("context_window") or 0) >= 1_000_000, model

    judge_tier = tiers["tier/aux-judge"]
    assert judge_tier.get("min_context") >= 262144
    assert judge_tier.get("min_reasoning") in ("basic", "solid")
    assert judge_tier.get("max_cost_per_m") <= 0.50
    assert judge_tier.get("fallback_policy") == "fail_closed"


def test_base_aux_compression_is_explicit_and_slow_enough():
    cfg = _load("config/desired/base/config.yaml")
    aux = _aux(cfg)

    assert aux.get("model") == "tier/compression-1m"
    assert str(aux.get("model")).startswith("tier/")
    assert aux.get("provider") == "zai", (
        "provider:auto resolves the deepseek/ prefix to the direct vendor and "
        "bypasses the router; pin the local router provider")
    assert aux.get("base_url") == PROXY
    assert int(aux.get("timeout") or 0) >= 300
    assert int(aux.get("context_length") or 0) >= 1_000_000
    chain = aux.get("fallback_chain") or []
    assert not any("qwen2.5-coder" in str(item.get("model")) for item in chain)
    assert not any("v4-pro" in str(item.get("model")) for item in chain)


def test_manager_delta_does_not_reintroduce_small_or_fail_open_values():
    cfg = _load("config/desired/profiles/manager.delta.yaml")
    comp = cfg.get("compression") or {}
    model = cfg.get("model") or {}
    aux = _aux(cfg)

    assert int(model.get("context_length") or 0) >= 1_000_000
    assert int(comp.get("threshold_tokens") or 0) == 500000
    assert comp.get("abort_on_summary_failure") is True

    # The aux lane is inherited from base; if the delta ever sets it, it must
    # not reintroduce the 256k tier alias.
    if aux:
        assert str(aux.get("model")).startswith("tier/") or aux.get("model") == "tier/compression-1m"
        assert int(aux.get("context_length") or 0) >= int(comp.get("threshold_tokens") or 0)


def test_manager_key_ledger_matches_the_profile_delta():
    """The legacy key ledger must not revert the file-level WS4 config."""
    state = json.loads((ROOT / "config" / "desired" / "state.json").read_text())
    entries = {(e.get("target"), e.get("key")): e.get("value")
               for e in state.get("entries", [])}

    assert entries[("manager.profile.config", "agent.max_turns")] == 50
    assert entries[("manager.profile.config", "compression.threshold")] == 0.6998
    assert entries[("manager.profile.config", "agent.gateway_notify_interval")] == 300
    assert entries[("manager.config", "auxiliary.compression.model")] == \
        "tier/compression-1m"
    assert entries[("manager.config", "auxiliary.compression.provider")] == "zai"
    assert entries[("manager.config", "auxiliary.compression.timeout")] == 300


def test_manager_goal_judge_is_router_pinned():
    """goal_judge must not use provider:auto with a deepseek/ model prefix.

    2026-11-03: auto parsed the prefix, selected the direct DeepSeek vendor,
    and the gateway answered "I couldn't connect to the AI model service"
    because DEEPSEEK_API_KEY was absent. zai + base_url keeps it on the router.
    """
    cfg = _load("config/desired/manager/config.yaml")
    g = ((cfg.get("auxiliary") or {}).get("goal_judge") or {})
    assert g.get("provider") == "zai"
    assert g.get("model") == "tier/aux-judge"
    assert g.get("base_url") == PROXY
    chain = g.get("fallback_chain") or []
    assert not any("qwen2.5-coder" in str(i.get("model")) for i in chain)


def test_role29_seeds_the_main_env_with_the_router_placeholder_key():
    """The main gateway uses provider:zai too; it needs the placeholder key.

    Role 29 only seeded worker profiles. The main ~/.hermes/.env was left
    without GLM_API_KEY, so the main Signal profile failed model resolution.
    """
    s = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    assert "{{ hermes_home }}/.env" in s
    assert "GLM_API_KEY=proxy-injects-own-key" in s
    assert "if grep -q '^GLM_API_KEY='" in s
