#!/usr/bin/env python3
"""Tests for fleet_scheduler._advertise_transport (Phase W2.1).

Semantics: public only if allowlisted; private only if opted in; everything else
node-local; fail closed only when no map exists at all.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))
spec = importlib.util.spec_from_file_location("fs", FLEET / "fleet_scheduler.py")
fs = importlib.util.module_from_spec(spec)
sys.modules["fs"] = fs
spec.loader.exec_module(fs)

PUB = {"boards": ["auditable-voting", "fips"]}
PRIV = {"merchant-routing": {"repo": "x"}, "llm-routing": {"repo": "y"}}
LOCAL = {"boards": ["admin", "art-jeff"]}


def test_no_map_fails_closed():
    assert fs._advertise_transport("fips", None, None, None) is None


def test_allowlisted_is_public():
    assert fs._advertise_transport("fips", PUB, PRIV, LOCAL) == "public"


def test_opted_in_is_private():
    assert fs._advertise_transport("merchant-routing", PUB, PRIV, LOCAL) == "private"


def test_local_only_never_advertised():
    assert fs._advertise_transport("admin", PUB, PRIV, LOCAL) is None


def test_default_is_node_local():
    assert fs._advertise_transport("some-new-board", PUB, PRIV, LOCAL) is None


def test_boardset_normalizes():
    assert fs._boardset(PUB) == {"auditable-voting", "fips"}
    assert fs._boardset(PRIV) == {"merchant-routing", "llm-routing"}
    assert fs._boardset(None) == set()
