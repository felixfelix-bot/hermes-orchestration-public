#!/usr/bin/env python3
"""tier/manager-min + tier/worker-heavy must not lead with the dead glm-5.3.

Measured 2026-10-16: the recurring `HTTP 503 all providers exhausted |
model=glm-5.3` came from these tiers (a 2026-10-13 deepseek-400 stopgap) listing
`glm-5.3` FIRST with `fallback_model: glm-5.3` — while z.ai `ours` weekly was
100% (glm-5.3's only cheap carrier locked). Every manager/worker turn hit the
dead slug first. The stopgap's stated revert condition ("once the proxy
reasoning_content pad ships") is met (zai_proxy.py pad, 2026-10-13).

The first candidate must therefore be a LIVE lane alias (`hermes/workhorse`),
and the fallback must be a live slug.
"""
from __future__ import annotations

import yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIERS = ROOT / "state" / "fleet" / "model_tiers.yaml"

# A live, always-carried alias. `glm-5.3` is z.ai-weekly-gated, so it must NOT
# lead and must NOT be the fallback.
_LIVE_LEADERS = {"hermes/workhorse", "deepseek/deepseek-flash", "glm-5.2",
                 "deepseek/deepseek-v4.1-flash-1214"}


def _tier(name: str) -> dict:
    return yaml.safe_load(TIERS.read_text())["tiers"][name]


def test_manager_min_does_not_lead_with_dead_glm():
    spec = _tier("tier/manager-min")
    cands = spec["candidates"]
    assert cands, spec
    assert cands[0] in _LIVE_LEADERS, (
        f"tier/manager-min leads with {cands[0]!r}; the glm-5.3-first stopgap is "
        "stale (z.ai weekly locked) and causes the recurring 503")
    assert spec.get("fallback_model") != "glm-5.3", spec.get("fallback_model")


def test_worker_heavy_does_not_lead_with_dead_glm():
    spec = _tier("tier/worker-heavy")
    cands = spec["candidates"]
    assert cands[0] in _LIVE_LEADERS, (
        f"tier/worker-heavy leads with {cands[0]!r}; stale glm-5.3-first stopgap")
    assert spec.get("fallback_model") != "glm-5.3", spec.get("fallback_model")


def test_live_slug_remains_a_candidate():
    # The fix reorders, it does not drop capacity: deepseek-flash stays present.
    for name in ("tier/manager-min", "tier/worker-heavy"):
        assert "deepseek/deepseek-flash" in _tier(name)["candidates"], name


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
