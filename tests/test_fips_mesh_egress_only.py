#!/usr/bin/env python3
"""Contract tests: non-fleet FIPS peers are EGRESS-ONLY.

The operator laptop T14 is the trusted machine that AI does not touch. Access is
T14 -> fleet, never fleet -> T14. These tests pin that invariant so a future
edit cannot silently re-open mesh inbound on a peer (or re-drop the [fips_peers]
group from the inventory).
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "03-fips-mesh"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = (ROLE / "tasks" / "main.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()


def test_default_allows_ingress_for_fleet_nodes():
    # Fleet nodes must keep opening SSH + management on fips0.
    assert DEFAULTS["fips_allow_mesh_ingress"] is True


def test_ingress_dropin_is_gated_by_the_flag():
    assert "fips_allow_mesh_ingress | bool" in TASKS
    # the render task must not install ssh/hermes nfts unconditionally
    assert "Remove fips0 inbound service allows when mesh ingress is disabled" in TASKS
    assert "state: absent" in TASKS


def test_fips_peers_group_exists_and_is_egress_only():
    assert "[fips_peers]" in INVENTORY, "[fips_peers] was dropped by an inventory rewrite"
    block = INVENTORY.split("[fips_peers]", 1)[1]
    # stop at the next group header, if any
    line = next(l for l in block.splitlines() if l.strip().startswith("t14 "))
    assert "fips_allow_mesh_ingress=false" in line
    assert "ansible_connection=local" in line


def test_t14_is_not_a_fleet_member():
    hermes = INVENTORY.split("[hermes]", 1)[1].split("\n[", 1)[0]
    members = {l.split()[0] for l in hermes.splitlines() if l.strip() and not l.startswith("#")}
    assert "t14" not in members


def test_egress_peers_get_keys_only_and_loopback_ssh():
    # The peer SSH posture is IaC in role 03 (no ad-hoc script).
    assert "00-hermes-keys-only.conf" in TASKS
    assert "00-hermes-loopback.conf" in TASKS
    assert "AuthenticationMethods publickey" in TASKS
    assert "ListenAddress 127.0.0.1" in TASKS
    assert "/usr/sbin/sshd -t" in TASKS
    # the ad-hoc T14 loopback drop-in from the first rollout is migrated away
    assert "00-hermes-t14-loopback.conf" in TASKS


def test_bootstrap_controller_resolution_is_robust():
    boot = (ROOT / "scripts" / "fleet" / "t14-fips-bootstrap.sh").read_text()
    # .fips first (works off-LAN); mDNS name as a fallback; skip under --skip-sync.
    assert "node-a.fips" in boot
    assert "controller check skipped (--skip-sync)" in boot
    assert "CONTROLLERS_DEFAULT" in boot

