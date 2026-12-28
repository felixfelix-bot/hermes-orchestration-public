#!/usr/bin/env python3
"""codex_waste_alert: fire when the Codex window resets mostly unused."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("cwa", HERE / "codex_waste_alert.py")
cwa = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cwa)

NOW = 1_000_000.0
POL = {"enabled": True, "within_hours": 6.0, "used_pct_below": 60.0}


def _q(used, hours_to_reset):
    return {"used_pct": used, "reset_at": NOW + hours_to_reset * 3600}


def test_fires_when_window_expires_mostly_unused():
    ok, msg = cwa.evaluate(_q(10, 3), POL, NOW)
    assert ok is True and "WASTED" in msg


def test_silent_when_used_enough():
    assert cwa.evaluate(_q(80, 3), POL, NOW)[0] is False


def test_silent_when_far_from_reset():
    assert cwa.evaluate(_q(10, 48), POL, NOW)[0] is False


def test_silent_when_disabled():
    assert cwa.evaluate(_q(10, 3), {**POL, "enabled": False}, NOW)[0] is False


def test_silent_when_no_quota():
    assert cwa.evaluate(None, POL, NOW)[0] is False
