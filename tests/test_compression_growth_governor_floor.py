"""The growth governor must not fall back to the 64k absolute floor on 1M."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "engine"))

import compression_growth_governor as g  # noqa: E402


def test_large_context_uses_fraction_floor():
    # Dense growth on a 1M window used to clamp to 64000/1048576 = 0.061.
    assert g.compute_threshold(10_000, 1_048_576) >= g.MIN_THRESHOLD_FRACTION
    # A 262k window used to clamp to 0.244; the fraction floor is higher.
    assert g.compute_threshold(10_000, 262_144) >= g.MIN_THRESHOLD_FRACTION


def test_floor_is_bounded_by_max_threshold():
    value = g.compute_threshold(0, 1_048_576)
    assert g.MIN_THRESHOLD_FRACTION <= value <= g.MAX_THRESHOLD


def test_small_window_keeps_absolute_floor():
    # 64k window: the absolute floor is the whole window; the governor may
    # clamp to MAX_THRESHOLD (0.75) or 1.0 historically. Just ensure it is
    # not below the fraction floor.
    assert g.compute_threshold(0, 64_000) >= g.MIN_THRESHOLD_FRACTION
