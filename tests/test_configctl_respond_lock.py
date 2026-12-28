#!/usr/bin/env python3
"""Regression: the responder lock must not NameError on `fcntl`.

Found 2026-10-19 on the pre-deploy converge gate (scripts/fleet/run-converge.sh):
`configctl.py respond` died with

    NameError: name 'fcntl' is not defined

in `_desired_lock`, so every converge was skipped with rc=3 (the gate treated
the crash as unresolved divergence). The module used `fcntl.flock` but never
imported it; the `finally` block unlocked unconditionally, so even the failed
acquire path raised from cleanup.

The test runs the real module against a scratch CONFIGCTL_HOME (never the live
lock) and pins: acquire/release works, re-acquire works, and a second lock
holder times out instead of reconciling unlocked.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONFIGCTL = ROOT / "scripts" / "governance" / "configctl.py"


def _load():
    spec = importlib.util.spec_from_file_location("configctl_lock_under_test", CONFIGCTL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def ctl(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIGCTL_HOME", str(tmp_path))
    return _load()


def test_lock_acquires_and_releases(ctl):
    with ctl._desired_lock(timeout=0):
        pass
    # releasing must allow the next acquire (no dangling flock / NameError)
    with ctl._desired_lock(timeout=0):
        pass


def test_lock_times_out_when_another_holder_exists(ctl):
    with ctl._desired_lock(timeout=0):
        with pytest.raises(ctl.LockTimeout):
            with ctl._desired_lock(timeout=0.1):
                pass
