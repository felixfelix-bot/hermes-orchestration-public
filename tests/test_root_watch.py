#!/usr/bin/env python3
"""Tests for root_watch follower behaviour (2026-10-12 shared-proxy rollout).

Two fixes from the live node-f rollout:
* the follower env MUST bracket an IPv6 leader, or socat's
  ``TCP6:<addr>:<port>`` mis-parses and the forward cannot connect;
* a follower MUST stop its own credential-less local proxy, or it holds
  ``127.0.0.1:9099`` and inference silently falls back to it (the astra 503).

Run: python3 -m pytest tests/test_root_watch.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import root_watch as rw  # noqa: E402

SRC = (ROOT / "scripts" / "fleet" / "root_watch.py").read_text()
ROLE17 = (ROOT / "roles" / "17-root-active" / "tasks" / "main.yml").read_text()


def test_env_leader_brackets_ipv6():
    assert rw.env_leader("fd00:db8::1") == \
        "[fd00:db8::1]"


def test_env_leader_keeps_already_bracketed():
    assert rw.env_leader("[fd97::1]") == "[fd97::1]"


def test_env_leader_passes_hostname_through():
    assert rw.env_leader("node-a.fips") == "node-a.fips"


def test_follower_stops_the_local_proxy():
    # the follow branch must stop zai-proxy so the forward can bind 9099
    assert 'stop", "zai-proxy.service"' in SRC
    assert "ROUTER_LEADER={env_leader(addr)}" in SRC


def test_role17_installs_socat():
    assert "socat" in ROLE17
    assert "apt" in ROLE17
