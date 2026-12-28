#!/usr/bin/env python3
"""Contract tests for keys-only SSH in roles/01-node-hardening.

sshd uses the FIRST value it obtains for each keyword, and sshd_config.d drop-ins
load in lexical order. The previous role wrote 99-hermes-hardening.conf, which is
SHADOWED by cloud-init's 50-cloud-init.conf (PasswordAuthentication yes) and by a
provider 00-shc-root-login.conf (PermitRootLogin yes) — so the fleet's keys-only
intent was silently defeated on 5+ nodes (incl. the public VPS). These tests pin
the fix: the managed file sorts first, the shadowing drop-ins are removed, and
the config is validated before reload.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = (ROOT / "roles" / "01-node-hardening" / "tasks" / "main.yml").read_text()

MANAGED = "00-hermes-keys-only.conf"
SHADOWERS = ("50-cloud-init.conf", "00-shc-root-login.conf")


def test_managed_dropin_sorts_first():
    # A 00-* name is what actually makes the policy win under sshd's first-value rule.
    assert MANAGED in TASKS
    assert MANAGED.startswith("00-")


def test_legacy_shadowed_dropin_no_longer_written():
    assert "/etc/ssh/sshd_config.d/99-hermes-hardening.conf" not in TASKS


def test_shadowing_dropins_are_removed():
    assert "state: absent" in TASKS
    for name in SHADOWERS:
        assert name in TASKS, f"{name} must be removed (it shadows the policy)"
    assert "99-hermes-hardening.conf" in TASKS  # legacy file also cleaned up


def test_keys_only_directives_present():
    for directive in (
        "PasswordAuthentication",
        "PermitRootLogin",
        "PubkeyAuthentication yes",
        "KbdInteractiveAuthentication",
        "ChallengeResponseAuthentication no",
    ):
        assert directive in TASKS


def test_authenticationmethods_is_publickey_when_password_disabled():
    assert "AuthenticationMethods publickey" in TASKS
    # only emitted when password auth is OFF (bootstrap may keep a hole)
    assert "if not (hardening_ssh_password_auth | bool)" in TASKS


def test_config_validated_before_reload():
    assert "/usr/sbin/sshd -t" in TASKS
    # validation must be gated on the same change as the reload
    assert "sshd_dropin.changed" in TASKS


def test_tasks_file_is_valid_yaml():
    # A Jinja control line at column 0 inside a `content: |` block scalar makes
    # the whole tasks file un-parseable and aborts every converge (caught live by
    # the deploy --check canary). Guard it.
    docs = yaml.safe_load(TASKS)
    assert isinstance(docs, list) and docs

