#!/usr/bin/env python3
"""Unit tests for credential_guard (fleet identity = example-user only).

Run: python3 scripts/fleet/test_credential_guard.py
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cg = _load("credential_guard")

GH_STATUS = """github.com
  \u2713 Logged in to github.com account example-user (/home/fleet/.config/gh/hosts.yml)
  - Active account: true
  - Git operations protocol: https
"""

REMOTES = """fork\thttps://github.com/fleet/tollgate.git (fetch)
fork\thttps://github.com/fleet/tollgate.git (push)
origin\thttps://github.com/OpenTollGate/tollgate.git (fetch)
origin\thttps://github.com/OpenTollGate/tollgate.git (push)
fleet\thttps://github.com/example-user/tollgate.git (push)
"""


def test_parse_active_gh():
    assert cg.parse_active_gh(GH_STATUS) == "example-user"
    assert cg.parse_active_gh("") is None


def test_parse_cred_user():
    url = "https://" + "example-user" + ":" + "token" + "@example.invalid\n"
    assert cg.parse_cred_user(url) == "example-user"
    assert cg.parse_cred_user("") is None


def test_push_owners_only_push_lines():
    owners = dict((name, o) for o, name in cg.push_owners(REMOTES))
    assert owners == {"fork": "fleet", "origin": "OpenTollGate", "fleet": "example-user"}


def test_violations_flags_denylisted_push_remote():
    v = cg.violations_in_remotes(REMOTES, deny={"fleet"})
    assert v == [("fleet", "fork")]


def test_violations_ignores_upstream_and_fleet():
    v = cg.violations_in_remotes(REMOTES, deny={"fleet"})
    # only the fleet push is a violation; upstream + fleet push are not denied
    assert v == [("fleet", "fork")]


def test_no_violation_when_all_fleet():
    text = "origin\thttps://github.com/example-user/repo.git (push)\n"
    assert cg.violations_in_remotes(text, deny={"fleet"}) == []


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
