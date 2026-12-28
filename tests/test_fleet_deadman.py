#!/usr/bin/env python3
"""Tests for the dead-man switch's cross-node state.db watchdog."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import fleet_deadman as dm  # noqa: E402


def test_peer_state_db_down_detects_corruption():
    assert dm._peer_state_db_down(None) is None
    assert dm._peer_state_db_down({}) is None
    assert dm._peer_state_db_down({"components": {}}) is None
    assert dm._peer_state_db_down(
        {"components": {"state_db": {"status": "ok", "detail": "x"}}}) is None
    assert dm._peer_state_db_down(
        {"components": {"state_db": {"status": "down", "detail": "manager: malformed"}}}
    ) == "manager: malformed"
    assert dm._peer_state_db_down(
        {"components": {"state_db": {"status": "down"}}}) == "state_db down"
