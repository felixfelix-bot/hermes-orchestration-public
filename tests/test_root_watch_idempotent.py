#!/usr/bin/env python3
"""Contract tests — root_watch.py follower forward must be idempotent (2026-10-13).

node-f: root-watch.timer runs every ~10 s; the follower branch restarted
router-forward.service unconditionally each tick, tearing down the socat forward
mid-stream. The gateway streams its LLM requests, so every ~10 s an in-flight
stream was dropped -> EmptyStreamError (bytes=0) + APIConnectionError, and the
operator saw "model provider failed after retries". Restart only on drift.

Run: python3 -m pytest tests/test_root_watch_idempotent.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "fleet" / "root_watch.py"

spec = importlib.util.spec_from_file_location("root_watch_mod", SRC)
rw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rw)


def test_forward_env_brackets_ipv6():
    assert rw.forward_env("fd97:77d4::1", 9099) == "ROUTER_LEADER=[fd97:77d4::1]\nROUTER_PORT=9099\n"


def test_forward_env_ipv4_unbracketed():
    assert rw.forward_env("192.0.2.2.43", 9099) == "ROUTER_LEADER=192.0.2.2.43\nROUTER_PORT=9099\n"


def test_no_restart_when_unchanged_and_active():
    desired = rw.forward_env("fd97::1", 9099)
    assert rw.needs_forward_restart(desired, desired, True) is False


def test_restart_on_target_change():
    assert rw.needs_forward_restart("ROUTER_LEADER=old\n", rw.forward_env("new", 9099), True) is True


def test_restart_when_inactive():
    desired = rw.forward_env("fd97::1", 9099)
    assert rw.needs_forward_restart(desired, desired, False) is True


def test_source_uses_the_guard():
    src = SRC.read_text()
    assert "needs_forward_restart(current, desired, forward_active)" in src
    # the raw unconditional restart line must be gone
    assert '_sh(_user("restart", "router-forward.service"))' not in src
