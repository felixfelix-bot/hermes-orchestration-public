"""Config-as-code placement registry invariants.

The real state/fleet/placement.json must resolve every singleton to one capable
candidate and agree with router.json / roles.json. Negative fixtures prove the
validator fails closed on duplicate/unknown/missing-capability shapes.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/placement_registry.py"

spec = importlib.util.spec_from_file_location("placement_registry", SCRIPT)
pr = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(pr)

PLACEMENT = json.loads((ROOT / "state/fleet/placement.json").read_text())
NODES = json.loads((ROOT / "state/fleet/nodes.json").read_text())
ROLES = json.loads((ROOT / "state/fleet/roles.json").read_text())
ROUTER = json.loads((ROOT / "state/fleet/router.json").read_text())


def test_real_placement_is_valid():
    errors = pr.validate(PLACEMENT, nodes=NODES, roles=ROLES, router=ROUTER)
    assert errors == [], "\n".join(errors)


def test_real_placement_matches_router_pin_and_site_obs_host():
    assert pr.active(PLACEMENT, "shared-router") == ROUTER["active"]
    assert pr.anchor(PLACEMENT) == ROUTER["active"]
    # The site input is the deployment owner for observability.host.
    site_text = (ROOT / "site/hermes.yaml").read_text()
    obs_host = pr.active(PLACEMENT, "observability")
    assert f"host: {obs_host}" in site_text
    assert pr.is_active(PLACEMENT, "observability", obs_host)
    assert not pr.is_active(PLACEMENT, "observability", "node-f")


def test_every_active_holder_is_keep_always_on():
    keep = set(pr.keep_always_on(PLACEMENT))
    for node, singletons in pr.active_by_node(PLACEMENT).items():
        assert node in keep, f"{node} holds {singletons} but is not keep_always_on"


def test_duplicate_active_value_rejected():
    bad = copy.deepcopy(PLACEMENT)
    bad["singletons"]["observability"]["active"] = ["node-c", "node-b"]
    errors = pr.validate(bad, nodes=NODES)
    assert any("must be a single node id" in e for e in errors)


def test_active_must_be_candidate():
    bad = copy.deepcopy(PLACEMENT)
    bad["singletons"]["observability"]["candidates"] = ["node-d", "node-b"]
    errors = pr.validate(bad, nodes=NODES)
    assert any("is not in candidates" in e for e in errors)


def test_active_must_have_required_capability():
    bad = copy.deepcopy(PLACEMENT)
    bad["singletons"]["labgrid"]["candidates"] = ["node-f", "node-a"]
    bad["singletons"]["labgrid"]["required_capabilities"] = ["cap:lab-node-f"]
    bad["singletons"]["labgrid"]["active"] = "node-a"
    errors = pr.validate(bad, nodes=NODES)
    assert any("node-a lacks required capabilities" in e for e in errors)
    assert any("active 'node-a' is not in candidates" not in e for e in errors)


def test_unknown_node_rejected():
    bad = copy.deepcopy(PLACEMENT)
    bad["node_capabilities"]["ghost"] = ["cap:fleet-node"]
    errors = pr.validate(bad, nodes=NODES)
    assert any("unknown fleet node 'ghost'" in e for e in errors)


def test_missing_roster_node_rejected():
    bad = copy.deepcopy(PLACEMENT)
    bad["node_capabilities"].pop("node-g")
    errors = pr.validate(bad, nodes=NODES)
    assert any("'node-g' is missing from node_capabilities" in e for e in errors)


def test_lease_must_exist_in_roles_json():
    bad = copy.deepcopy(PLACEMENT)
    bad["singletons"]["labgrid"]["lease"] = "fleet-not-a-lease"
    errors = pr.validate(bad, nodes=NODES, roles=ROLES)
    assert any("fleet-not-a-lease" in e and "roles.json" in e for e in errors), errors


def test_router_pin_mismatch_rejected():
    bad = copy.deepcopy(PLACEMENT)
    bad["singletons"]["shared-router"]["active"] = "node-a"
    errors = pr.validate(bad, nodes=NODES, router=ROUTER)
    assert any("disagrees with router.json active" in e for e in errors)


def test_cli_check_status_and_active():
    base = [sys.executable, str(SCRIPT)]
    ok = subprocess.run(
        base + [
            "check", "--nodes", str(ROOT / "state/fleet/nodes.json"),
            "--roles", str(ROOT / "state/fleet/roles.json"),
            "--router", str(ROOT / "state/fleet/router.json"), "--json",
        ],
        text=True, capture_output=True,
    )
    assert ok.returncode == 0, ok.stderr
    assert json.loads(ok.stdout)["ok"] is True

    act = subprocess.run(
        base + ["active", "shared-router"], text=True, capture_output=True
    )
    assert act.returncode == 0
    assert act.stdout.strip() == ROUTER["active"]

    # A temporary broken config must exit non-zero (fail closed).
    tmp = subprocess.run(
        base + ["check", "--json"], text=True, capture_output=True,
        env={**__import__("os").environ, "HERMES_PLACEMENT_FILE": str(ROOT / "nope.json")},
    )
    assert tmp.returncode == 1
    assert json.loads(tmp.stdout)["ok"] is False
