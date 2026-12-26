#!/usr/bin/env python3
"""Ollama V4.1 lane wiring — completes PLAN-fleet-governance Phase 14 item 14.2.

Live evidence 2026-09-25:
  * Ollama RETIRED ``deepseek-v4-flash:0731`` — POST
    https://ollama.com/v1/chat/completions with that model → HTTP 410
    ("was retired at 2026-09-25 00:00:00 -0700 PDT").
  * The replacement tag is ``deepseek-v4.1-flash`` (HTTP 429 weekly-limit ⇒ exists).
  * Authed GET https://ollama.com/api/tags returned exactly 17 tags: ``glm-5.1``
    and ``qwen3.5:397b`` are GONE from the catalog.
  * ``ollama_cloud_4`` is a live lane (present in /quota and in
    ``_PROVIDER_MODEL_NAMES``) but was MISSING from ``PROVIDER_MODELS``, so the
    flat router could never pick it.

These tests pin the wiring: every ollama lane advertises the canonical
``deepseek/deepseek-flash``, translates it to the live native tag
``deepseek-v4.1-flash``, and never advertises the retired ids.

Run: /usr/bin/python3 -m pytest tests/test_ollama_v41_lane_wiring.py -q
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"

# Load BOTH engine modules from THIS repo explicitly and register them under
# their canonical names. flat_router puts ~/.hermes/bot ahead of its own
# directory on sys.path (deployed-host layout) and resolves zai_proxy lazily at
# call time, so a plain `import` picks up the DEPLOYED (stale) copies and masks
# the repo change under test.
import importlib.util  # noqa: E402

sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load("zai_proxy")
# zai_proxy may have re-ordered sys.path — put the repo dirs back in front so
# flat_router resolves the in-repo helpers (router_state, src/*).
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))
fr = _load("flat_router")

# ollama_cloud_3 was REMOVED 2026-10-04 (403 subscription payment past due;
# operator will not renew). It is deliberately absent here and pinned absent by
# tests/test_ollama_cloud_3_lane_removed.py — the lane exists in NO registry, so
# parametrising over it would assert wiring for a lane that must not come back.
OLLAMA_LANES = ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4")

# Models retired / dropped from the ollama live catalog on 2026-09-25.
RETIRED = ("deepseek/deepseek-v4-flash", "glm-5.1", "qwen3.5:397b")

# Exactly the 17 tags authed GET https://ollama.com/api/tags returned 2026-09-25.
CATALOG_17 = (
    "glm-5.2", "glm-5.3", "glm-5.3-flash", "kimi-k2.6", "kimi-k2.7-code",
    "kimi-k3", "minimax-m2.7", "minimax-m3", "mistral-large-3:675b",
    "nemotron-3-nano:30b", "nemotron-3-super", "nemotron-3-ultra",
    "gpt-oss:20b", "gpt-oss:120b", "gemma4:31b", "deepseek-v4.1-flash",
    "deepseek-v4-pro:0813",
)


@pytest.fixture
def catalog_file(tmp_path, monkeypatch):
    """Point the runtime phantom guard at a temp state file (bot-test style)."""
    state_path = tmp_path / "live_catalog_state.json"
    now = time.time()
    state = {
        "fetched_at": now,
        "providers": {
            lane: {
                "models": sorted(CATALOG_17),
                "fetched_at": now,
                "catalog_complete": True,
                "allowlist_extra": [],
            }
            for lane in OLLAMA_LANES
        },
    }
    monkeypatch.setattr(fr, "_LIVE_CATALOG_PATH", state_path)
    monkeypatch.setattr(fr, "_live_catalog_cache", {"mtime": 0.0, "providers": {}})
    state_path.write_text(json.dumps(state))
    return state_path


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_advertises_v41_canonical(lane):
    """Each ollama lane routes the canonical V4.1 id."""
    assert "deepseek/deepseek-flash" in fr.PROVIDER_MODELS[lane], \
        f"{lane} does not advertise deepseek/deepseek-flash"


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_drops_retired_models(lane):
    """Retired/dropped ids must be gone from every ollama lane."""
    for m in RETIRED:
        assert m not in fr.PROVIDER_MODELS[lane], \
            f"{lane} still advertises retired {m!r}"


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_keeps_v4_pro(lane):
    """v4-pro is still live on ollama (deepseek-v4-pro:0813) — keep it."""
    assert "deepseek/deepseek-v4-pro" in fr.PROVIDER_MODELS[lane]


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_is_classified_as_included(lane):
    """A routed lane must be classified, or it is priced as per-token.

    Mirrors the repo's own consistency test
    (scripts/engine/test_time_aware_pricing.py::test_all_providers_classified):
    every PROVIDER_MODELS key needs a PROVIDER_TIER entry.
    """
    assert fr.PROVIDER_TIER[lane] == "included"


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_translates_to_live_tag(lane):
    """Dispatch must send the LIVE native tag, not the retired one."""
    mapping = zp._PROVIDER_MODEL_NAMES[lane]
    assert mapping["deepseek/deepseek-flash"] == "deepseek-v4.1-flash"
    assert mapping["deepseek/deepseek-v4-pro"] == "deepseek-v4-pro:0813"


def test_no_retired_tag_anywhere_in_translation_map():
    """The retired native tag must not survive in any provider's name map."""
    for prov, mapping in zp._PROVIDER_MODEL_NAMES.items():
        for canon, native in mapping.items():
            assert native != "deepseek-v4-flash:0731", \
                f"{prov}.{canon} still translates to the retired :0731 tag"


def test_canonicalize_v41_flash():
    assert fr.canonicalize_model("deepseek-v4.1-flash") == "deepseek/deepseek-flash"


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_guard_passes_wired_lane(catalog_file, lane):
    """The runtime phantom guard must accept the wired canonical lane."""
    assert fr._passes_live_catalog_guard(lane, "deepseek/deepseek-flash") is True


def test_guard_passes_native_v41_tag(catalog_file):
    assert fr._passes_live_catalog_guard("ollama_cloud", "deepseek-v4.1-flash") is True


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_retired_tag_still_resolves_to_the_live_v41_tag(catalog_file, lane):
    """DOCTRINE CHANGE 2026-09-27 (pr/ds-v41-consolidation).

    This test used to assert ``_passes_live_catalog_guard(lane,
    "deepseek-v4-flash:0731") is False`` — i.e. a caller spelling the RETIRED
    ollama tag failed the guard. The retired tag is now an ALIAS of the V4.1
    canonical (flat_router.MODEL_ALIASES): a caller that still spells it is
    served by the live ``deepseek-v4.1-flash`` tag instead of getting a 410. The
    guard therefore PASSES, and that is the intended end state — the dispatch
    target is the live V4.1 tag, never the retired one (see
    test_no_retired_tag_anywhere_in_translation_map above).
    """
    assert fr.canonicalize_model("deepseek-v4-flash:0731") == "deepseek/deepseek-flash"
    assert fr._passes_live_catalog_guard(lane, "deepseek-v4-flash:0731") is True
    # …and the dispatch it produces is the LIVE tag, never the retired one.
    assert fr._resolve_model_for_provider(lane, "deepseek-v4-flash:0731") == \
        "deepseek-v4.1-flash"


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_guard_still_blocks_a_genuinely_absent_model(catalog_file, lane):
    """The phantom guard must keep its blocking power (no vacuous green).

    Regression guard for the change above: a model that is neither in the live
    catalog nor resolvable through an alias must still be rejected.
    """
    assert fr._passes_live_catalog_guard(lane, "totally-absent-model-xyz") is False
    assert fr._passes_live_catalog_guard(lane, "glm-5.1") is False  # dropped 2026-09-25


# ── dispatch arm: a candidate that cannot dispatch is worse than absent ──────
# Adding oc4 to PROVIDER_MODELS makes it a candidate. _make_dispatch_fn() only
# built the ollama arm for oc/_2/_3, so oc4 fell through to _dispatch_external,
# which has no EXTERNAL_PROVIDERS entry for it — oc4 would be chosen on price
# and then never dispatch. These two tests pin the arm and the flat-rate tier.

@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_has_ollama_dispatch_arm(lane):
    fn = fr._make_dispatch_fn(lane)
    assert fn is not None, f"{lane} has NO dispatch function"
    assert fn.__name__ == "_dispatch_ollama", (
        f"{lane} dispatches via {fn.__name__}, not the ollama arm "
        f"(_try_ollama_cloud_any)"
    )


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_is_flat_rate_provider(lane):
    """Flat/included lanes skip the per-token funding check."""
    assert lane in fr._FLAT_RATE_PROVIDERS, \
        f"{lane} missing from _FLAT_RATE_PROVIDERS (funding check would apply)"
    assert fr.PROVIDER_TIER.get(lane) == "included", \
        f"{lane} tier is {fr.PROVIDER_TIER.get(lane)!r}, expected 'included'"


@pytest.mark.parametrize("lane", OLLAMA_LANES)
def test_lane_has_seed_rate(lane):
    assert fr._SEED_RATES.get(lane) == pytest.approx(0.40), \
        f"{lane} seed rate is {fr._SEED_RATES.get(lane)!r}, expected 0.40"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
