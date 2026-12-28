#!/usr/bin/env python3
"""No local lanes in manager/delegation tiers (pr/dispatch-offload-queue).

The manager (and delegated work) must never run on an underpowered on-box model.
The historical `tier/manager-min.fallback_model: qwen2.5-coder:3b` both timed out
during an outage and risked 3B-quality manager output — so no manager/delegation
tier may reference a local lane, as a candidate OR a fallback.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TIERS = (yaml.safe_load((ROOT / "state" / "fleet" / "model_tiers.yaml").read_text())
         or {}).get("tiers") or {}

# Tier aliases whose work must never land on a local (on-box) model.
MANAGER_DELEGATION_TIERS = ("tier/manager-min", "tier/delegation")

# A local lane: the on-box ollama model(s) / the ollama_local lane name.
LOCAL_RE = re.compile(r"(qwen2\.5-coder|ollama_local|:(?:1\.3b|3b)\b)", re.IGNORECASE)


def _local_hits(models) -> list[str]:
    return [str(m) for m in models if LOCAL_RE.search(str(m))]


def test_manager_delegation_tiers_have_no_local_fallback():
    for name in MANAGER_DELEGATION_TIERS:
        spec = TIERS.get(name) or {}
        fb = str(spec.get("fallback_model") or "")
        assert not LOCAL_RE.search(fb), f"{name} fallback_model is a local lane: {fb!r}"


def test_manager_delegation_candidates_have_no_local_models():
    for name in MANAGER_DELEGATION_TIERS:
        spec = TIERS.get(name) or {}
        hits = _local_hits(spec.get("candidates") or [])
        assert not hits, f"{name} candidates include a local lane: {hits}"


def test_manager_min_fallback_is_remote_not_local():
    """2026-10-12: manager-min MUST carry a terminal fallback_model (a dry
    candidate pool otherwise returns the bare alias and the flat router 503s
    permanently) — and it must be a REMOTE lane, never the removed on-box 3B."""
    spec = TIERS.get("tier/manager-min") or {}
    fb = str(spec.get("fallback_model") or "")
    assert fb, "tier/manager-min must pin a terminal fallback_model"
    assert not LOCAL_RE.search(fb), f"manager-min fallback is a local lane: {fb!r}"
