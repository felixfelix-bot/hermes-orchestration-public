#!/usr/bin/env python3
"""Pin the DeepSeek alias→lane invariants (D-3), config-as-code.

DOCTRINE CHANGE 2026-09-27 (pr/ds-v41-consolidation). This module used to assert
the OPPOSITE of what it asserts now:

  OLD (retired): "no silent substitution" — where a lane mapped both
  ``deepseek/deepseek-flash`` (V4.1) and ``deepseek/deepseek-v4-flash`` (V4), the
  two had to resolve to DIFFERENT upstream names, and ``deepseek/deepseek-v4-flash``
  must never be re-pointed at a ``4.1`` model.

  That rule kept ~20% of DeepSeek-family volume on genuinely OLDER V4 weights
  (chutes' ``DeepSeek-V4-Flash-0731-TEE``, neuralwatt/openrouter/deepinfra's
  ``deepseek-v4-flash``, ppq, opencode_go, deepseek-direct) — including the ollama
  tag ``deepseek-v4-flash:0731`` that ollama RETIRED on 2026-09-25 (HTTP 410).

  NEW: DeepSeek V4 Flash and DeepSeek V4.1 Flash are different models, and V4.1
  is both better and cheaper. The family has EXACTLY ONE canonical,
  ``deepseek/deepseek-flash`` (V4.1). Every legacy spelling ALIASES to it, which
  mirrors DeepSeek's own vendor behaviour (legacy names accepted, served with
  V4.1 Flash weights at Flash pricing) — so this is canonicalization, not
  substitution. Operator directive 2026-09-27 (verbatim): "please note that
  deepseek v4 flash and deepseek v4.1 flash are not the same. I want to make sure
  that we send our traffic through v4.1 flash, not through v4 flash."

Two properties that *must* now hold in zai_proxy._PROVIDER_MODEL_NAMES:

1. No lane maps the canonical (or any legacy spelling of it) to a genuine
   OLDER-V4 upstream name. Those names may exist under the canonical's V4.1
   translation only.
2. The retired ``deepseek-v4-flash:0731`` ollama tag is not a dispatch target
   anywhere, and no lane re-introduces a legacy DeepSeek-flash key — the legacy
   ids are resolved by flat_router.MODEL_ALIASES before a lane ever sees them.

The full family-level guard lives in tests/test_deepseek_v41_single_canonical.py.
See also state/reports/deepseek-alias-lane-verification-2026-09-25.md (the old
doctrine's evidence) — superseded by this file.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
for _p in (str(ENGINE), str(ENGINE / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

spec = importlib.util.spec_from_file_location("zai_proxy", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec)
sys.modules["zai_proxy"] = zp
spec.loader.exec_module(zp)

_fr_spec = importlib.util.spec_from_file_location(
    "flat_router_alias_doctrine", ENGINE / "flat_router.py")
fr = importlib.util.module_from_spec(_fr_spec)
sys.modules["flat_router_alias_doctrine"] = fr
_fr_spec.loader.exec_module(fr)

CANONICAL = "deepseek/deepseek-flash"

#: Native upstream names that mean "the older V4 weights".
OLDER_V4_NATIVES = (
    "deepseek/deepseek-v4-flash",      # openrouter / ppq
    "deepseek-v4-flash",               # neuralwatt / opencode_go / deepseek-direct
    "deepseek-ai/DeepSeek-V4-Flash",   # deepinfra
    "deepseek-v4-flash:0731",          # ollama (RETIRED 2026-09-25)
)

#: Legacy spellings that must all canonicalize to CANONICAL.
LEGACY = (
    "deepseek-flash",
    "deepseek-v4.1-flash",
    "deepseek/deepseek-v4.1-flash",
    "deepseek-v4-flash",
    "deepseek/deepseek-v4-flash",
    "deepseek/v4-flash",
    "deepseek-v4-flash-0731",
    "deepseek-v4-flash:0731",
)


def test_no_lane_maps_the_flash_canonical_to_older_v4_weights():
    bad = []
    for prov, m in zp._PROVIDER_MODEL_NAMES.items():
        for key, native in m.items():
            if fr.canonicalize_model(key) != CANONICAL:
                continue
            # chutes is the deliberate opt-in lane: its own distinct id may only
            # ever carry the older-V4 TEE slug, and it must not be reachable from
            # the canonical or a legacy spelling (canonicalize_model would have
            # left the distinct id alone, so this branch is unreachable for it).
            if prov == "chutes":
                bad.append((prov, key, native, "chutes must not serve the canonical"))
                continue
            if str(native) in OLDER_V4_NATIVES:
                bad.append((prov, key, native, "older-V4 upstream for a V4.1 id"))
    assert not bad, f"lanes still route flash traffic to older V4 weights: {bad}"


def test_retired_0731_ollama_tag_is_never_a_dispatch_target():
    bad = [(prov, key, native)
           for prov, m in zp._PROVIDER_MODEL_NAMES.items()
           for key, native in m.items()
           if native == "deepseek-v4-flash:0731"]
    assert not bad, f"the retired ollama tag survived as a dispatch target: {bad}"


def test_no_lane_rekeys_a_legacy_flash_id():
    """Legacy ids are resolved by MODEL_ALIASES before a lane sees them.

    Keeping a legacy key in a lane's translation map is how the fleet silently
    kept serving older weights; the maps must carry the canonical only.
    """
    bad = []
    for prov, m in zp._PROVIDER_MODEL_NAMES.items():
        for legacy in ("deepseek/deepseek-v4-flash", "deepseek-v4-flash"):
            if legacy in m:
                bad.append((prov, legacy, m[legacy]))
    assert not bad, (
        "a lane re-introduced a legacy DeepSeek-flash dispatch key (it now "
        f"aliases to V4.1 — remove it): {bad}"
    )


def test_every_legacy_spelling_canonicalizes_to_the_v4_canonical():
    for spelling in LEGACY:
        assert fr.canonicalize_model(spelling) == CANONICAL, (
            f"{spelling!r} -> {fr.canonicalize_model(spelling)!r}, "
            f"expected {CANONICAL!r}"
        )


def test_canonical_lane_maps_still_target_v41():
    """The canonical must translate to a native 4.1 id on every lane that has one.

    ``deepseek`` (Direct) uses its own bare V4.1 id (``deepseek-flash``); the
    vendor accepts the legacy name and serves V4.1. ``chutes`` carries no V4.1
    slug at all and is checked separately above.
    """
    for prov, m in zp._PROVIDER_MODEL_NAMES.items():
        v = m.get(CANONICAL)
        if v is None or prov == "chutes":
            continue
        if prov == "deepseek":
            assert v == "deepseek-flash", f"deepseek: {v!r}"
            continue
        assert "4.1" in str(v).lower(), f"{prov}: {CANONICAL} -> {v!r} (not 4.1)"
