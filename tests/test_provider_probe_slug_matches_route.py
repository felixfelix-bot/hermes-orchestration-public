#!/usr/bin/env python3
"""provider_probe must test a lane on a slug the router ROUTES to it.

Measured 2026-10-16: the flat router routes glm-5.2/glm-5.3 to `opencode_go`
(state/fleet/lane_model_coverage.json), but provider_probe tested opencode_go on
`deepseek-v4-pro`. So opencode_go reported `healthy=true` while it could not
serve the glm slugs callers actually send → a lane that fails every real request
still read healthy, hiding the recurring `glm-5.3` 503.

This guard ties each probe canary to a model the router routes to that lane.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "state" / "manager" / "scripts" / "provider_probe.py"
COVERAGE = REPO / "state" / "fleet" / "lane_model_coverage.json"


def _probe_providers() -> dict:
    """Extract the PROVIDERS dict literal from provider_probe.py."""
    tree = ast.parse(PROBE.read_text())
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "PROVIDERS":
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if getattr(t, "id", "") == "PROVIDERS":
                    return ast.literal_eval(node.value)
    raise AssertionError("PROVIDERS not found")


def _coverage_models(lane: str) -> list[str]:
    d = json.loads(COVERAGE.read_text())
    lanes = d.get("lanes", {})
    entry = lanes.get(lane)
    return list(entry.get("models", [])) if isinstance(entry, dict) else []


def _norm(s: str) -> str:
    """Normalize a slug for cross-namespace compare.

    The probe uses provider-native ids (``deepseek-v4-pro``); the router registry
    uses canonical ids (``deepseek/deepseek-v4-pro``). Compare on the final path
    segment, lowercased.
    """
    return str(s).strip().lower().rsplit("/", 1)[-1]


def test_opencode_go_probe_model_is_routed_by_the_router():
    """opencode_go is the lane whose probe model most diverged from traffic.

    (Other lanes deliberately probe provider-native V4.1 slugs, so a global
    invariant is NOT asserted — see the module docstring. opencode_go is the
    lane that reads healthy while the router routes glm/id slugs it fails.)
    """
    providers = _probe_providers()
    _base, _keys, model = providers["opencode_go"]
    routed = _coverage_models("opencode_go")
    assert routed, "lane_model_coverage has no opencode_go entry"
    routed_norm = {_norm(m) for m in routed}
    assert _norm(model) in routed_norm, (
        f"provider_probe tests opencode_go on {model!r}, which the router does "
        f"NOT route to it (routed={routed}) — the lane reads healthy while it "
        f"cannot serve real traffic")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
