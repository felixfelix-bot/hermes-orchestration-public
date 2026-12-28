#!/usr/bin/env python3
"""Contract tests for scripts/fleet/ssh-drift-check.sh and ssh-keys-only.sh.

These pin the read-only drift checker (keys-only + whitelist fingerprint +
one-way-egress assertion) and the break-glass keys-only drop-in so a future edit
cannot weaken the checks quietly.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
DRIFT = FLEET / "ssh-drift-check.sh"
KEYSONLY = FLEET / "ssh-keys-only.sh"


def test_scripts_exist_and_parse():
    for p in (DRIFT, KEYSONLY):
        assert p.is_file(), f"missing {p}"
        r = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_drift_check_asserts_keys_only():
    t = DRIFT.read_text()
    assert "passwordauthentication no" in t
    assert "permitrootlogin no" in t
    assert "authenticationmethods publickey" in t
    assert "keys_sha=" in t


def test_drift_check_has_egress_assertion():
    t = DRIFT.read_text()
    assert "--egress" in t
    assert "t14.fips" in t
    # successful reachability must be reported as DRIFT
    assert "DRIFT (fleet CAN reach t14)" in t


def test_keys_only_dropin_sorts_first_and_disables_password():
    t = KEYSONLY.read_text()
    assert "00-hermes-keys-only.conf" in t
    assert "PasswordAuthentication no" in t
    assert "PermitRootLogin no" in t
    assert "AuthenticationMethods publickey" in t
    # must clean the shadowing drop-ins
    assert "50-cloud-init.conf" in t
    assert "00-shc-root-login.conf" in t


def test_role01_ships_a_gated_drift_cron():
    role = ROOT / "roles" / "01-node-hardening"
    defaults = yaml.safe_load((role / "defaults" / "main.yml").read_text())
    tasks = (role / "tasks" / "main.yml").read_text()
    assert defaults.get("hardening_ssh_drift_cron") is False  # opt-in
    assert "hermes-ssh-drift" in tasks
    assert "hardening_ssh_drift_cron | bool" in tasks
    # cron passes --self so the self node is checked locally (no alias needed)
    assert "--self {{ fleet_node" in tasks


def test_drift_check_supports_self():
    t = DRIFT.read_text()
    assert "--self" in t
    assert "checked locally" in t


