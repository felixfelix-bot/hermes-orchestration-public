#!/usr/bin/env python3
"""Config-as-code invariants for the disk-autopilot policies (role 24).

`state/fleet/disk_guard.json` is the canonical guard policy;
`state/fleet/disk_guard_nodes.json` is the per-node warn/critical overlay;
`state/fleet/disk_offload.json` is the offload-tier policy. Role 24 renders the
guard policy and installs the offload script. This test fails if those drift or
if a node's thresholds are non-sensical.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "state" / "fleet"
GUARD = json.loads((FLEET / "disk_guard.json").read_text())
NODES = json.loads((FLEET / "disk_guard_nodes.json").read_text())
OFFLOAD = json.loads((FLEET / "disk_offload.json").read_text())
PROFILE = json.loads((FLEET / "profile_offload.json").read_text())
ROLE = ROOT / "roles" / "24-disk-reaper"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def test_guard_policy_has_action_ladder_keys():
    for k in ("path", "warn_gb", "critical_gb", "reclaim_on_critical",
              "journal_keep_mb", "apt_clean", "offload_on_critical"):
        assert k in GUARD, f"disk_guard.json missing {k}"


def test_offload_policy_safe_defaults():
    assert OFFLOAD["enabled"] is False
    assert OFFLOAD["store_mount"] == ""
    assert OFFLOAD["min_size_mb"] > 0
    assert OFFLOAD["idle_days"] >= 1
    assert "offload" in OFFLOAD["classes"]


def test_node_thresholds_are_sane():
    assert "default" in NODES
    for node, th in NODES.items():
        if node.startswith("_"):
            continue
        assert th["critical_gb"] > 0, node
        assert th["warn_gb"] > th["critical_gb"], node


def test_node-a_thresholds_raised_off_the_old_12g():
    assert NODES["node-a"]["warn_gb"] >= 50
    assert NODES["node-a"]["critical_gb"] >= 40


def test_role_defaults_define_threshold_fallback_from_reserve():
    assert "disk_warn_gb" in DEFAULTS and "disk_critical_gb" in DEFAULTS
    for var in ("disk_warn_gb", "disk_critical_gb"):
        assert "fleet_disk_reserve_gb" in str(DEFAULTS[var]), var


def test_role_wires_policies_and_offload_script():
    assert "disk_guard_nodes.json" in TASKS
    assert "disk_offload.py" in TASKS
    # disk_offload.py imports offload_guard.py from its own dir — it must be
    # installed alongside or the deployed script crashes (caught in deploy).
    assert "offload_guard.py" in TASKS
    # The offload tier's source: disk_survey.py + its policy.
    assert "disk_survey.py" in TASKS
    assert "disk_offload_store_mount" in TASKS
    assert (FLEET / "disk_guard.json").exists()


def test_offload_fails_closed_without_store_sentinel():
    """2026-11-03: the base policy said `offload_on_critical: true` fleet-wide
    while node-f had no /mnt/cw-store, so a disk-full event tried to offload onto
    a missing mount. Offload may only render on when the store is adopted AND
    its sentinel file exists; the base value must be the safe default."""
    assert GUARD["offload_on_critical"] is False
    assert "disk_offload_sentinel_stat" in TASKS
    assert "disk_offload_ready" in TASKS
    assert "'offload_on_critical': disk_offload_ready | bool" in TASKS


def test_phase_b_profile_offload_wiring():
    assert PROFILE["enabled"] is False
    assert PROFILE["idle_days"] >= 1
    assert "manager" in PROFILE["protected"]
    assert "profile_offload.py" in TASKS
    assert "profile-offload" in TASKS


def test_rendered_policies_are_declared_rendered_live():
    """t_0abdbcbc: these three were flagged DRIFTED_LIVE_NEWER fleet-wide.

    Role 24 RENDERS the live copies (base | combine per-node/store facts), so
    byte-equality against the repo base can never hold. The manifest must declare
    them rendered_live — otherwise the repo_drift_check byte comparison reports a
    permanent false positive that blocks the no_live_drift gate for every code
    card. This ties the render (asserted above) to the audit exemption.
    """
    man = json.loads((FLEET / "managed_files.json").read_text())
    rendered = set(man.get("rendered_live", {}).get("paths") or [])
    for rel in ("state/fleet/disk_guard.json", "state/fleet/disk_offload.json",
                "state/fleet/profile_offload.json"):
        assert rel in rendered, f"{rel} is role-24 rendered but not declared rendered_live"
        assert man["rendered_live"]["writers"].get(rel), rel
    # Role 29 seeds cn_holidays.json (force: no) and a weekly cron refreshes it.
    assert "state/fleet/cn_holidays.json" in rendered
