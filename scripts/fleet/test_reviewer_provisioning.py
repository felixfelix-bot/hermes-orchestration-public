"""Registry <-> provisioning consistency (card t_c76339fe, 2026-09-25).

The chooser may only route to profiles a dispatcher can actually spawn. Two
invariants keep that true at the config-as-code level:

1. Every lane in state/fleet/review_family_priority.json is ensured by role
   14-reviewer-pool (a `<hermes>/profiles/<name>` dir + config.yaml) — unless
   the entry explicitly opts out with `"provisioned": false` (an aspirational
   lane the chooser will skip on every node).
2. The detector's static FALLBACK_GATE2_CHAIN only names role-ensured
   profiles: a dead-router fallback to an unprovisioned lane is the same
   stuck-card failure the chooser filter prevents.

Runtime enforcement (chooser-level) lives in reviewer_assign.provisioned_profiles;
these tests pin the *declared* state so drift fails CI instead of a review card.
"""
import json
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
REGISTRY = REPO / "state" / "fleet" / "review_family_priority.json"
ROLE = REPO / "roles" / "14-reviewer-pool" / "tasks" / "main.yml"
DETECTOR = REPO / "state" / "manager" / "scripts" / "plebeian-review-detector.py"


def _registry_profiles() -> list[dict]:
    return json.loads(REGISTRY.read_text())["profiles"]


def _role_ensured_profiles() -> set[str]:
    """Profile names role 14 ensures (the 'Ensure reviewer profile dirs' loop)."""
    tasks = yaml.safe_load(ROLE.read_text())
    for task in tasks:
        if task.get("name") == "Ensure reviewer profile dirs":
            return {item["name"] for item in task["loop"]}
    raise AssertionError(f"'Ensure reviewer profile dirs' task not found in {ROLE}")


def _fallback_chain() -> tuple[str, ...]:
    m = re.search(r"FALLBACK_GATE2_CHAIN\s*=\s*\(([^)]*)\)", DETECTOR.read_text())
    assert m, f"FALLBACK_GATE2_CHAIN not found in {DETECTOR}"
    return tuple(sorted(set(re.findall(r"worker-reviewer-[a-z0-9_-]+", m.group(1)))))


def test_every_registry_lane_is_role_ensured_or_marked_not_provisioned():
    ensured = _role_ensured_profiles()
    missing = [p["profile"] for p in _registry_profiles()
               if p.get("provisioned") is not False
               and p["profile"] not in ensured]
    assert not missing, (
        f"registry lanes no role provisions (add to roles/14-reviewer-pool or mark "
        f"\"provisioned\": false): {missing} — the chooser would route review "
        f"cards to profiles no dispatcher can spawn (t_c76339fe)")


def test_fallback_gate2_chain_is_role_ensured():
    ensured = _role_ensured_profiles()
    missing = [c for c in _fallback_chain() if c not in ensured]
    assert not missing, (
        f"detector FALLBACK_GATE2_CHAIN names unprovisioned profiles {missing}; "
        f"a dead-router fallback must still be spawnable on every node")


def test_registry_entries_follow_the_marker_convention():
    """`fleet_queue.reviewer_profile` maps `reviewer:<suffix>` -> worker-reviewer-<suffix>;
    a registry entry that breaks the convention has no routable marker."""
    bad = [p["profile"] for p in _registry_profiles()
           if not p["profile"].startswith("worker-reviewer-")]
    assert not bad, f"registry entries without the worker-reviewer- prefix: {bad}"


if __name__ == "__main__":
    ok = True
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except AssertionError as e:
                ok = False; print("FAIL", name, "-", e)
    sys.exit(0 if ok else 1)
