#!/usr/bin/env python3
"""Contract tests for roles/07-fleet-sudo (Plan Part C).

The role separates the automation identity (`fleet-admin`, scoped NOPASSWD) from
the operator identity (password-required sudo). It must be INERT by default and
must fail closed (visudo) when enabled — a bad sudoers file would lock out sudo.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "07-fleet-sudo"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = (ROLE / "tasks" / "main.yml").read_text()
PLAYBOOK = (ROOT / "playbook-fleet-sudo.yml").read_text()
RUNBOOK = ROOT / "docs" / "RUNBOOK-fleet-sudo-separation.md"


def test_inert_by_default():
    assert DEFAULTS["fleet_sudo_enabled"] is False


def test_tasks_are_valid_yaml():
    docs = yaml.safe_load(TASKS)
    assert isinstance(docs, list) and docs


def test_every_destructive_task_is_gated():
    # No task may touch a node unless fleet_sudo_enabled is true.
    assert TASKS.count("fleet_sudo_enabled | bool") >= 5


def test_creates_separate_automation_account_with_key():
    assert "fleet_sudo_admin_user" in TASKS
    assert "ansible.posix.authorized_key" in TASKS
    assert "NOPASSWD" in TASKS


def test_removes_operator_nopasswd_and_requires_password():
    assert "Remove blanket NOPASSWD drop-ins" in TASKS
    assert "Require a password for operator sudo" in TASKS


def test_validates_sudoers_fail_closed():
    assert "visudo -cf /etc/sudoers" in TASKS


def test_playbook_and_runbook_present():
    assert "07-fleet-sudo" in PLAYBOOK
    assert "hosts: hermes" in PLAYBOOK
    assert RUNBOOK.is_file()


def test_prework_defaults_are_set():
    # Operator account + hermes allowlist derive from the per-host vars at apply
    # time (step 1), and the automation public key is committed as code.
    assert DEFAULTS["fleet_sudo_operator_users"] == ["{{ hermes_operator_user }}"]
    assert DEFAULTS["fleet_sudo_hermes_allow"], "hermes allowlist must be enumerated"
    assert DEFAULTS["fleet_sudo_admin_pubkey_file"].endswith("state/fleet/fleet_admin.pub")


def test_fleet_admin_public_key_committed():
    pub = (ROOT / "state" / "fleet" / "fleet_admin.pub").read_text().strip()
    assert pub.startswith("ssh-ed25519 ")
    # exactly one key line, no stray comments
    assert len([l for l in pub.splitlines() if l.strip()]) == 1


def test_authorized_key_works_in_check_mode():
    # deploy.sh runs a mandatory --check first; authorized_key errors in check
    # mode unless an explicit `path` is given (the user does not exist yet).
    assert "path: \"{{ fleet_sudo_admin_home }}/.ssh/authorized_keys\"" in TASKS
    assert "fleet_sudo_admin_home" in DEFAULTS


def test_nopasswd_removal_is_the_last_become_task():
    # Removing the operator NOPASSWD grants takes away this run's own sudo path,
    # so it must come after every other task (else the play fails mid-converge).
    assert TASKS.index("Remove blanket NOPASSWD drop-ins") > TASKS.index(
        "Validate sudoers"
    )
    assert TASKS.index("Remove blanket NOPASSWD drop-ins") > TASKS.index(
        "Narrow NOPASSWD allowlist for the hermes agent"
    )



