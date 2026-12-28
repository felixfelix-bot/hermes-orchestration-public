#!/usr/bin/env python3
"""Tests for fleet_health preserving the components block on rewrite."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_health as fh  # noqa: E402


def test_preserve_components_carries_forward():
    prev = {"components": {"state_db": {"status": "ok"}}, "components_ts": 5,
            "load1": 9}
    out = fh._preserve_components({"load1": 1}, prev)
    assert out["components"] == {"state_db": {"status": "ok"}}
    assert out["components_ts"] == 5
    assert out["load1"] == 1


def test_preserve_components_new_wins():
    prev = {"components": {"old": 1}}
    out = fh._preserve_components({"components": {"new": 1}}, prev)
    assert out["components"] == {"new": 1}


def test_preserve_components_empty_prev():
    assert fh._preserve_components({"x": 1}, {}) == {"x": 1}
    assert fh._preserve_components({"x": 1}, None) == {"x": 1}
