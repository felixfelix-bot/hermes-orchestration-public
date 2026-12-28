#!/usr/bin/env python3
"""Registry drift guard for the openai_codex lane (t_c6be1643).

The Codex allow-list drifts every few weeks. If a declared slug is not in the
account's live catalog the lane dispatches a dead id -> HTTP 400 -> failover,
which is the documented "registered but serves nothing" trap. This pins the
declared set to the catalog observed live on 2026-10-06
(GET /backend-api/codex/models?client_version=1.0.0), so a silent drift is a red
test, not a production surprise. Update BOTH the set here and the registry
together when the catalog changes.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import flat_router  # noqa: E402

#: Account's live Codex catalog, 2026-10-06.
CODEX_LIVE_CATALOG = {
    "gpt-5.5", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "gpt-6-sol", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-astra",
    "gpt-reserve", "codex-auto-review",
}

#: Fleet-internal routing ids the lane serves that are NOT account slugs (so they
#: are excluded from the catalog-drift pin). 2026-10-08: the general workhorse
#: alias, so OpenAI competes for general work under the price market.
CODEX_FLEET_ALIASES = {"hermes/workhorse"}


def test_registry_matches_the_live_catalog():
    declared = flat_router.PROVIDER_MODELS["openai_codex"] - CODEX_FLEET_ALIASES
    missing = CODEX_LIVE_CATALOG - declared
    extra = declared - CODEX_LIVE_CATALOG
    assert not missing and not extra, (
        f"openai_codex registry drift:\n"
        f"  live catalog (2026-10-06): {sorted(CODEX_LIVE_CATALOG)}\n"
        f"  registered:                {sorted(declared)}\n"
        f"  missing from registry:       {sorted(missing)}\n"
        f"  extra in registry:         {sorted(extra)}\n"
        f"Update BOTH flat_router.PROVIDER_MODELS['openai_codex'] and "
        f"zai_proxy._PROVIDER_MODEL_NAMES['openai_codex'] together with this list."
    )


def test_every_registered_codex_model_is_routable():
    for model in CODEX_LIVE_CATALOG:
        assert flat_router.is_model_routable(model), model


def test_lane_is_internal_only():
    # Reselling subscription quota breaches the provider ToS; the lane must
    # never be a market participant.
    assert "openai_codex" in flat_router.DOXED_PROVIDERS


def test_general_alias_is_declared_and_routable():
    # 2026-10-10: OpenAI is strictly spatial/vision/review. The general alias is
    # declared on the DeepSeek lane (still routable), NOT on openai_codex, so
    # general work can never select gpt-6-astra.
    assert flat_router.GENERAL_ALIAS in flat_router.PROVIDER_MODELS["deepseek"]
    assert flat_router.GENERAL_ALIAS not in flat_router.PROVIDER_MODELS["openai_codex"]
    assert flat_router.is_model_routable(flat_router.GENERAL_ALIAS)
