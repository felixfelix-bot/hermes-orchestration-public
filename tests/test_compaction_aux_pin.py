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


def test_manager_aux_compression_is_explicit_and_fits():
    cfg = _load("config/desired/manager/config.yaml")
    comp = cfg.get("compression") or {}
    aux = _aux(cfg)

    assert comp.get("abort_on_summary_failure") is True
    assert int(comp.get("threshold_tokens") or 0) == 500000
    assert int((cfg.get("model") or {}).get("context_length") or 0) >= 1_000_000

    assert aux.get("model") == "deepseek/deepseek-flash"
    assert "tier/" not in str(aux.get("model"))
    assert aux.get("base_url") == PROXY
    assert int(aux.get("timeout") or 0) >= 300
    assert int(aux.get("context_length") or 0) >= int(comp.get("threshold_tokens") or 0)

    chain = aux.get("fallback_chain") or []
    assert chain, "compression fallback_chain must not be empty"
    assert any(item.get("model") == "qwen2.5-coder:3b" for item in chain)
    assert not any("v4-pro" in str(item.get("model")) for item in chain)


def test_base_aux_compression_is_explicit_and_slow_enough():
    cfg = _load("config/desired/base/config.yaml")
    aux = _aux(cfg)

    assert aux.get("model") == "deepseek/deepseek-flash"
    assert "tier/" not in str(aux.get("model"))
    assert aux.get("base_url") == PROXY
    assert int(aux.get("timeout") or 0) >= 300
    assert int(aux.get("context_length") or 0) >= 1_000_000

    chain = aux.get("fallback_chain") or []
    assert any(item.get("model") == "qwen2.5-coder:3b" for item in chain)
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
        assert "tier/" not in str(aux.get("model"))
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
        "deepseek/deepseek-flash"
