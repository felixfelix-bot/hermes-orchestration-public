#!/usr/bin/env python3
"""Contract tests for the public-SSH-hole closure in roles/01-node-hardening.

AUDIT-2026-12-04 H1. `hardening_bootstrap_allow_public_ssh` defaulted TRUE and
was never flipped, so fleet nodes carried `22/tcp ALLOW Anywhere` indefinitely
while `state/fleet/public_ports.json` declared management to be "NetBird-only
and NOT listed here". The port was not reachable from the internet at audit
time (verified from an off-network host), but the config guaranteed it would be
the moment a rule was re-added or a node was rebuilt from defaults.

These tests pin the two halves of the fix: the default is closed, AND the task
that closes the hole cannot run on a node that has no other way in.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "01-node-hardening"
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS_TEXT = (ROLE / "defaults" / "main.yml").read_text()
TASKS = yaml.safe_load(TASKS_TEXT)
DEFAULTS = yaml.safe_load(DEFAULTS_TEXT)


def _task(name_fragment: str) -> dict:
    for task in TASKS:
        if name_fragment in str(task.get("name", "")):
            return task
    raise AssertionError(f"no task matching {name_fragment!r}")


def test_bootstrap_public_ssh_defaults_to_closed():
    assert DEFAULTS["hardening_bootstrap_allow_public_ssh"] is False, (
        "the public SSH hole must default CLOSED; onboarding opts in explicitly"
    )


def test_close_task_refuses_to_run_without_a_mesh_path():
    """Closing the hole is only safe once another path exists.

    Without the `hardening_mesh_up` condition, a node that failed to join the
    mesh would have its last management path deleted on the next converge.
    """
    task = _task("Close the public SSH bootstrap hole")
    when = task["when"]
    when_list = when if isinstance(when, list) else [when]
    joined = " ".join(str(cond) for cond in when_list)
    assert "hardening_mesh_up" in joined, (
        f"close task must be gated on hardening_mesh_up; got {when!r}"
    )
    assert "not (hardening_bootstrap_allow_public_ssh | bool)" in joined


def test_forwarding_is_disabled_in_the_managed_dropin():
    for directive in ("X11Forwarding no", "AllowAgentForwarding no"):
        assert directive in TASKS_TEXT, f"{directive} missing from the drop-in"


def test_public_ports_manifest_does_not_list_ssh():
    """The manifest is the declared intent; SSH must never appear in it."""
    manifest = yaml.safe_load((ROOT / "state" / "fleet" / "public_ports.json").read_text())
    for node, ports in manifest.get("nodes", {}).items():
        assert 22 not in ports, f"{node} declares SSH publicly, contradicting the comment"
        assert "22" not in {str(p) for p in ports}


def test_managed_dropin_still_sorts_first_and_keeps_keys_only():
    """Regression guard: do not lose the keys-only policy while editing."""
    dropin = re.search(
        r"dest: /etc/ssh/sshd_config\.d/(\S+)", TASKS_TEXT
    )
    assert dropin and dropin.group(1).startswith("00-")
    for directive in ("PasswordAuthentication", "PermitRootLogin", "AuthenticationMethods publickey"):
        assert directive in TASKS_TEXT
