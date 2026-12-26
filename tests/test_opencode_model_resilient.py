#!/usr/bin/env python3
"""opencode's model must not be pinned to the dead glm-5.3 slug.

Measured 2026-10-16: `state/opencode/opencode.json` set
`"model": "zaiproxy/glm-5.3"` (provider zaiproxy -> the flat router at
localhost:9099). A concrete slug gets NO fall-through, so when glm-5.3 is
unavailable (z.ai `ours` weekly 100%) every opencode turn 503s — the recurring
`all providers exhausted | model=glm-5.3`.

The model must be a tier alias that the router resolves with fall-through, and
that tier alias must be declared in the provider's model list (opencode validates
ids against it).
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OC = ROOT / "state" / "opencode" / "opencode.json"


def _cfg() -> dict:
    return json.loads(OC.read_text())


def test_opencode_model_is_not_a_pinned_dead_slug():
    cfg = _cfg()
    model = cfg.get("model", "")
    assert "glm-5.3" not in model, (
        f"opencode model {model!r} pins the dead glm-5.3 slug (no fall-through)")


def test_opencode_model_is_a_declared_tier_alias():
    cfg = _cfg()
    model = cfg["model"]
    provider, _, mid = model.partition("/")
    assert mid.startswith("tier/"), f"expected a tier alias, got {model!r}"
    declared = cfg["provider"][provider]["models"]
    assert mid in declared, (
        f"opencode model {mid!r} is not declared in provider {provider!r} "
        "models (opencode validates ids against the provider list)")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
