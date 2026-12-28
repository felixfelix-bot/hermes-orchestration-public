#!/usr/bin/env python3
"""Probe canaries must be inside the lane's entitlement — in BOTH copies.

t_a70a53ba (2026-10-30). The t_5bb4fe41 fix (0c097a4f, 2026-10-25) reduced
``PROVIDER_MODELS`` for ``ollama_cloud_2`` / ``ollama_cloud_4`` to the ids their
free-plan accounts actually serve and moved the deep probe canary from the
premium ``deepseek-v4.1-flash`` to ``gemma4:31b`` — but only in
``scripts/fleet/provider_probe.py``. The copy the manager cron actually runs
(``state/manager/scripts/provider_probe.py`` -> ``~/.hermes/profiles/manager/
scripts/provider_probe.py``) kept the premium canary.

Consequence, measured live 2026-10-30 03:44 CET:

  * the 2-min probe deep-ticked oc2/oc4 with ``deepseek-v4.1-flash``;
  * ollama.com answered 402 ("not in the Free plan");
  * ``_merge_hysteresis`` treats 402/403 as DEFINITIVE -> ``gen_dead=true``,
    ``healthy=false`` (gen_fail_streak 2353 / 2354 in provider_probe.json);
  * ``flat_router._probe_says_unhealthy()`` read ``healthy is False`` and
    ``_get_effective_cost()`` short-circuited to ``+inf``;
  * ``/v1/route_quote`` priced EVERY id on both lanes as ``$inf/M`` — including
    gemma4:31b / gpt-oss:* / nemotron-* which those keys do serve (200).

The commit message of 0c097a4f claimed "the fleet-wide invariant is asserted
in the tests (canary must be a subset of the lane's registry)". The only guard
in the tree, ``test_provider_probe_slug_matches_route.py``, asserts opencode_go
alone, and it reads the *deployed* copy — so nothing caught the drift. These
tests close both holes: the invariant is asserted for the ollama free-plan
lanes, and the two in-repo copies must agree.
"""
from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))

import flat_router  # noqa: E402

DEPLOYED = ROOT / "state" / "manager" / "scripts" / "provider_probe.py"
FLEET = ROOT / "scripts" / "fleet" / "provider_probe.py"
COVERAGE = ROOT / "state" / "fleet" / "lane_model_coverage.json"

# Lanes whose accounts are on ollama's free plan: entitlement is PER-MODEL, so
# the canary must be an id the reduced registry advertises.
# Both historical free-plan lanes are retired. They intentionally have no
# entitlement and no probe canary may reactivate them.
FREE_PLAN_LANES: tuple[str, ...] = ()


def _providers(path: Path) -> dict:
    tree = ast.parse(path.read_text())
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "PROVIDERS":
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if getattr(t, "id", "") == "PROVIDERS":
                    return ast.literal_eval(node.value)
    raise AssertionError(f"PROVIDERS not found in {path}")


def _norm(s: str) -> str:
    return str(s).strip().lower().rsplit("/", 1)[-1]


def _coverage_models(lane: str) -> list[str]:
    entry = (json.loads(COVERAGE.read_text()).get("lanes") or {}).get(lane)
    return list(entry.get("models") or []) if isinstance(entry, dict) else []


@pytest.mark.parametrize("lane", FREE_PLAN_LANES)
def test_free_plan_canary_is_inside_lane_entitlement(lane: str) -> None:
    """The deployed probe must deep-tick a model the lane can actually serve."""
    canary = _providers(DEPLOYED)[lane][2]
    registry = {_norm(m) for m in flat_router.PROVIDER_MODELS.get(lane, set())}
    assert registry, f"{lane} has no reduced registry in flat_router"
    assert _norm(canary) in registry, (
        f"deployed provider_probe ticks {lane} with {canary!r}, which is NOT in "
        f"its entitlement {sorted(registry)} — upstream answers 402, the probe "
        f"latches gen_dead, and flat_router prices the whole lane +inf (t_a70a53ba)")
    routed = {_norm(m) for m in _coverage_models(lane)}
    assert _norm(canary) in routed, (
        f"{canary!r} is not a model the router routes to {lane} "
        f"(coverage={sorted(routed)})")


def test_deployed_probe_copy_matches_the_fleet_copy() -> None:
    """``state/manager/scripts`` is what cron runs; it must not drift from fleet.

    The t_5bb4fe41 fix landed in ``scripts/fleet/provider_probe.py`` only. Both
    files are tracked; the deployed one is the one that matters, and it silently
    kept the broken canary for five days.
    """
    deployed = _providers(DEPLOYED)
    fleet = _providers(FLEET)
    assert deployed == fleet, (
        "provider_probe PROVIDERS drift between the deployed copy "
        f"({DEPLOYED.relative_to(ROOT)}) and the fleet copy "
        f"({FLEET.relative_to(ROOT)}): "
        f"{ {k: (deployed.get(k), fleet.get(k)) for k in set(deployed) | set(fleet) if deployed.get(k) != fleet.get(k)} }")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
