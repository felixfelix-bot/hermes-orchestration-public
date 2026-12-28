"""Power-state policy invariants + guarded poweroff/wake experiments."""
from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/fleet_power.py"

spec = importlib.util.spec_from_file_location("fleet_power", SCRIPT)
fp = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(fp)

POWER = json.loads((ROOT / "state/fleet/power.json").read_text())
PLACEMENT = json.loads((ROOT / "state/fleet/placement.json").read_text())
NODES = json.loads((ROOT / "state/fleet/nodes.json").read_text())


def test_real_power_policy_is_valid():
    errors = fp.validate_power(POWER, placement=PLACEMENT, nodes=fp.load_nodes())
    assert errors == [], "\n".join(errors)


def test_anchor_and_keep_always_on_match_placement():
    assert POWER["anchor"] == PLACEMENT["anchor"]["active"]
    assert set(POWER["keep_always_on"]) == set(PLACEMENT["anchor"]["keep_always_on"])
    assert POWER["nodes"]["node-f"]["power_class"] == "anchor"
    assert POWER["nodes"]["node-g"]["recommended_action"] == "power_off_now"


def test_anchor_poweroff_is_blocked():
    result = fp.assess_node("node-f", POWER, placement=PLACEMENT)
    assert result["safe_to_poweroff"] is False
    assert "keep_always_on" in result["reasons"]
    assert "power_class:anchor" in result["reasons"]


def test_active_singleton_node_cannot_be_powered_off():
    # Even if someone flips keep_always_on off, an active singleton blocks it.
    power = copy.deepcopy(POWER)
    power["nodes"]["node-a"]["keep_always_on"] = False
    power["keep_always_on"] = [n for n in power["keep_always_on"] if n != "node-a"]
    result = fp.assess_node("node-a", power, placement=PLACEMENT)
    assert result["safe_to_poweroff"] is False
    assert "active_singleton:egress-dns" in result["reasons"]


def test_node-g_safe_to_poweroff_now_without_active_leases():
    result = fp.assess_node("node-g", POWER, placement=PLACEMENT)
    assert result["safe_to_poweroff"] is True
    assert result["reasons"] == []
    blocked = fp.assess_node("node-g", POWER, placement=PLACEMENT, active_leases={"node-g"})
    assert blocked["safe_to_poweroff"] is False
    assert "active_lease" in blocked["reasons"]


def test_conditions_and_unique_data_require_confirmation():
    dq = fp.assess_node("node-b", POWER, placement=PLACEMENT)
    assert dq["safe_to_poweroff"] is False
    assert "conditions_required" in dq["reasons"]
    assert "unique_data_requires_copy_confirmation" in dq["reasons"]
    confirmed = fp.assess_node(
        "node-b",
        POWER,
        placement=PLACEMENT,
        conditions_confirmed=True,
        data_copied_confirmed=True,
    )
    assert confirmed["safe_to_poweroff"] is True
    m73 = fp.assess_node("M73", POWER, placement=PLACEMENT)
    assert m73["safe_to_poweroff"] is False
    assert "unique_data_requires_copy_confirmation" in m73["reasons"]


def test_two_anchors_rejected():
    bad = copy.deepcopy(POWER)
    bad["nodes"]["node-a"]["power_class"] = "anchor"
    errors = fp.validate_power(bad, placement=PLACEMENT)
    assert any("exactly one power_class=anchor" in e for e in errors)


def test_power_capability_drift_rejected():
    bad = copy.deepcopy(POWER)
    bad["nodes"]["node-g"]["capabilities"] = ["cap:fleet-node"]
    errors = fp.validate_power(bad, placement=PLACEMENT)
    assert any("disagrees with placement.node_capabilities" in e for e in errors)


def test_power_cli_status_and_poweroff_refusal(tmp_path):
    base = [sys.executable, str(SCRIPT)]
    st = subprocess.run(
        base + ["status", "--json"], text=True, capture_output=True
    )
    assert st.returncode == 0, st.stderr
    payload = json.loads(st.stdout)
    assert payload["anchor"] == "node-f"
    assert payload["nodes"]["node-f"]["safe_to_poweroff"] is False

    blocked = subprocess.run(
        base + ["poweroff", "node-f", "--json"], text=True, capture_output=True
    )
    assert blocked.returncode == 2
    data = json.loads(blocked.stdout)
    assert data["ok"] is False and data["error"] == "blocked"

    dry = subprocess.run(
        base + ["poweroff", "node-g", "--json"], text=True, capture_output=True
    )
    assert dry.returncode == 0, dry.stderr
    data = json.loads(dry.stdout)
    assert data["ok"] is True and data["dry_run"] is True
    assert data["command"][-1] == "poweroff"
    assert data["command"][:2] == ["ssh", "-o"]

    # An active lease file blocks even the normally-safe node.
    leases = tmp_path / "leases.json"
    leases.write_text(json.dumps({"leases": [{"node": "node-g", "status": "active"}]}))
    leased = subprocess.run(
        base + ["poweroff", "node-g", "--leases", str(leases), "--json"],
        text=True, capture_output=True,
    )
    assert leased.returncode == 2
    assert "active_lease" in json.loads(leased.stdout)["assessment"]["reasons"]


def test_power_cli_conditions_guard():
    base = [sys.executable, str(SCRIPT)]
    refused = subprocess.run(
        base + ["poweroff", "node-b", "--json"], text=True, capture_output=True
    )
    assert refused.returncode == 2
    ok = subprocess.run(
        base + [
            "poweroff", "node-b", "--confirm-conditions",
            "--confirm-data-copied", "--json",
        ],
        text=True, capture_output=True,
    )
    assert ok.returncode == 0, ok.stderr
    assert json.loads(ok.stdout)["dry_run"] is True


def test_wake_fails_closed_without_wol_config():
    base = [sys.executable, str(SCRIPT)]
    res = subprocess.run(
        base + ["wake", "node-f", "--json"], text=True, capture_output=True
    )
    assert res.returncode == 2
    assert json.loads(res.stdout)["error"] == "wake_on_lan_not_configured"

    # A declared WoL MAC dry-runs and builds a valid magic packet.
    power = copy.deepcopy(POWER)
    power["nodes"]["node-g"]["wake_on_lan"] = {"method": "wol", "mac": "aa:bb:cc:dd:ee:ff"}
    result = fp.wake_node("node-g", power, apply=False)
    assert result["ok"] is True and result["applied"] is False
    assert len(fp._wol_packet("aa:bb:cc:dd:ee:ff")) == 102
