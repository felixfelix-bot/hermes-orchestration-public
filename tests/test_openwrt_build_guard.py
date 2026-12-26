#!/usr/bin/env python3
"""Tests for scripts/fleet/openwrt_build_guard.py (Phase V2)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "obg", ROOT / "scripts" / "fleet" / "openwrt_build_guard.py")
obg = importlib.util.module_from_spec(spec)
sys.modules["obg"] = obg
spec.loader.exec_module(obg)

POL = dict(obg.DEFAULT_POLICY)


def test_build_host_allowed():
    assert obg.decide("node-c", POL)["action"] == "allow"
    assert obg.decide("node-d", POL)["action"] == "allow"


def test_lan_host_offloads():
    d = obg.decide("node-a", POL)
    assert d["action"] == "offload"
    assert d["build_host"] == "node-c"


def test_no_fetch_allowed_anywhere():
    assert obg.decide("node-a", POL, local_fetch=False)["action"] == "allow"
    assert obg.decide("node-e", POL, local_fetch=False)["action"] == "allow"


def test_local_fetch_opt_in_allows_non_lan():
    pol = dict(POL, allow_local_internet_fetch=True)
    assert obg.decide("some-vps", pol)["action"] == "allow"
    # LAN hosts stay offloaded even with the opt-in — they are the metered nodes.
    assert obg.decide("node-a", pol)["action"] == "offload"


def test_unknown_host_offloads():
    assert obg.decide("random-box", POL)["action"] == "offload"
