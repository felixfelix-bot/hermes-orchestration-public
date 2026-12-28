#!/usr/bin/env python3
"""Guard: roles must not assume the Ansible connection user IS the hermes operator.

Use `hermes_operator_user` / `hermes_operator_home` (group_vars/all.yml) instead of
`ansible_user_id` / `ansible_env.HOME` / `ansible_user_dir`.

Context: the fleet is separating a `fleet-admin` automation identity from the
operator identity (docs/PLAN-operator-var-refactor.md). The first cutover canary
broke ~35 sites that keyed home/systemd/identity off the connection user, so this
lint blocks regressions.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = [
    ("ansible_user_id", re.compile(r"\bansible_user_id\b")),
    ("ansible_user_dir", re.compile(r"\bansible_user_dir\b")),
    (
        "ansible_env.HOME",
        re.compile(r"ansible_env(?:\.HOME|\[\s*['\"]HOME['\"]\s*\])"),
    ),
]


def _targets():
    for p in (ROOT / "roles").rglob("*"):
        if p.is_file() and p.suffix in (".yml", ".j2"):
            yield p
    for p in ROOT.glob("playbook-*.yml"):
        yield p



def test_no_connection_user_state_assumptions_in_roles():
    offenders = []
    for p in _targets():
        for i, line in enumerate(p.read_text(errors="ignore").splitlines(), 1):
            for name, rx in PATTERNS:
                if rx.search(line):
                    offenders.append(f"{p.relative_to(ROOT)}:{i}: {name}")
    assert not offenders, "connection-user state assumption(s):\n" + "\n".join(offenders)
