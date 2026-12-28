#!/usr/bin/env python3
"""Contract tests: opencode's `zaiproxy` catalog pins the router's CANONICAL set.

Operator directive 2026-10-15: the T14 peer and the fleet opencode nodes must
expose the models the flat router serves, minus internal routing aids, plus the
tier routing aliases, renamed to `Fleet Router (live)`, with a default model and
the provider npm package declared.

2026-10-15 (follow-up): the catalog is CANONICAL-ONLY (legacy `MODEL_ALIASES`
spellings are dropped — the router canonicalizes them, so listing them only
duplicated the picker) and each model carries its `limit.context` from
`model_context_registry.json` so opencode's auto-compaction trigger is correct.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _gen():
    spec = importlib.util.spec_from_file_location(
        "genoc", ROOT / "scripts" / "fleet" / "gen_opencode_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _zaiproxy_models(doc: dict) -> dict:
    return doc["provider"]["zaiproxy"]["models"]


def test_fleet_config_covers_the_full_resolvable_set():
    doc = json.loads((ROOT / "state/opencode/opencode.json").read_text())
    models = _zaiproxy_models(doc)
    missing = [m for m in _gen().catalog_ids() if m not in models]
    assert not missing, f"fleet zaiproxy catalog missing: {missing}"
    assert doc["provider"]["zaiproxy"]["name"] == "Fleet Router (live)"
    assert doc.get("model") == "zaiproxy/tier/fleet-3"


def test_peer_template_covers_the_full_resolvable_set():
    from jinja2 import Template
    tpl = (ROOT / "roles/89-router-peer-client/templates/opencode.json.j2").read_text()
    doc = json.loads(Template(tpl).render(
        router_peer_secret_file="/home/x/.config/opencode/secrets/router_share.key"))
    models = _zaiproxy_models(doc)
    missing = [m for m in _gen().catalog_ids() if m not in models]
    assert not missing, f"peer zaiproxy catalog missing: {missing}"
    assert doc["provider"]["zaiproxy"]["name"] == "Fleet Router (live)"
    assert doc.get("model") == "zaiproxy/tier/fleet-3"
    assert doc["provider"]["zaiproxy"]["options"]["baseURL"] == "http://127.0.0.1:9099/"


def test_internal_aids_are_excluded_but_tiers_included():
    ids = set(_gen().catalog_ids())
    for internal in ("hermes/workhorse", "codex-auto-review", "gpt-reserve"):
        assert internal not in ids
    assert "tier/visual-consultant" in ids and "tier/vision-plot" in ids


def test_provider_package_is_declared_for_fleet():
    pkg = json.loads((ROOT / "state/opencode/package.json").read_text())
    assert "@ai-sdk/openai-compatible" in pkg["dependencies"]


def test_catalog_is_canonical_only():
    """No alias-only id may appear; the router canonicalizes aliases anyway."""
    gen = _gen()
    extras = set(gen.EXTRA_ALIASES)
    alias_only = [m for m in gen.catalog_ids()
                  if m not in extras and gen.fr.canonicalize_model(m) != m]
    assert not alias_only, (
        "catalog lists alias-only ids (they only duplicate the picker; the "
        f"router decides the lane): {alias_only}")


def test_no_legacy_deepseek_spellings_in_catalog():
    ids = set(_gen().catalog_ids())
    legacy = {"deepseek-flash", "deepseek-v4.1-flash", "deepseek/deepseek-v4.1-flash",
              "deepseek-v4-flash", "deepseek/deepseek-v4-flash", "deepseek/v4-flash",
              "deepseek-v4-flash-0731", "deepseek-v4-flash:0731",
              "deepseek-v4-pro-0813", "deepseek-v4-pro:0813"}
    present = sorted(legacy & ids)
    assert not present, f"legacy DeepSeek spellings still exposed: {present}"


def test_limits_match_the_context_registry():
    """Every cataloged model with a registry entry carries the right context."""
    gen = _gen()
    ctx = gen.context_registry()
    doc = json.loads((ROOT / "state/opencode/opencode.json").read_text())
    models = _zaiproxy_models(doc)
    bad = []
    for mid, entry in models.items():
        want = ctx.get(mid)
        if not want:
            continue
        got = (entry.get("limit") or {}).get("context")
        if got != int(want):
            bad.append((mid, got, int(want)))
    assert not bad, f"limit.context drift (model, got, want): {bad}"
    # a representative reviewer/workhorse model must actually BE capped
    for mid in ("glm-5.3", "kimi-k3", "deepseek/deepseek-flash"):
        assert (models.get(mid) or {}).get("limit", {}).get("context"), mid


def test_tier_aliases_have_no_limit():
    """Routing tier aliases have no single window; they must not fake one."""
    doc = json.loads((ROOT / "state/opencode/opencode.json").read_text())
    models = _zaiproxy_models(doc)
    for alias in ("tier/vision-plot", "tier/visual-consultant"):
        assert alias in models, alias
        assert "limit" not in models[alias], alias
