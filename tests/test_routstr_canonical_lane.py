#!/usr/bin/env python3
"""Phase-J R1 / V4.1 consolidation: the routstr lanes' DeepSeek-flash wiring.

Parsed textually (regex) to avoid importing the heavy engine module.

DOCTRINE CHANGE 2026-09-27 (pr/ds-v41-consolidation): this module used to
require the routstr lanes to keep listing the LEGACY
``deepseek/deepseek-v4-flash`` id "for the no-substitution rule". That rule kept
a genuinely older V4 model selectable. The legacy id is now an ALIAS of the V4.1
canonical (flat_router.MODEL_ALIASES), so it must NOT be registered as a lane
model any more — a lane-registered legacy id is exactly how older V4 weights
kept getting served. The replacement assertions are stronger: the canonical must
be present, ``-v4-pro`` (a different model) must survive, and NO lane-registered
DeepSeek-flash id other than the canonical is allowed.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FR = ROOT / "scripts" / "engine" / "flat_router.py"

CANONICAL = "deepseek/deepseek-flash"
LEGACY_FLASH = "deepseek/deepseek-v4-flash"
PRO = "deepseek/deepseek-v4-pro"
LANES = ("routstr", "routstrd")


def _lane_set(lane: str) -> str:
    s = FR.read_text()
    m = re.search(r'"%s"\s*:\s*\{([^}]*)\}' % re.escape(lane), s)
    return m.group(1) if m else ""


def test_routstr_lanes_offer_canonical_v41_flash():
    for lane in LANES:
        assert CANONICAL in _lane_set(lane), (
            f"{lane} must list the canonical {CANONICAL} (v4.1)")


def test_routstr_lanes_do_not_register_a_legacy_flash_id():
    """The legacy flash id must be an ALIAS, not a lane-registered model."""
    for lane in LANES:
        body = _lane_set(lane)
        assert LEGACY_FLASH not in body, (
            f"{lane} still registers the legacy {LEGACY_FLASH!r} as its own "
            f"model — it aliases to {CANONICAL!r} now, so registering it only "
            f"re-opens the older-V4 path"
        )


def test_routstr_lanes_still_offer_pro():
    """deepseek-v4-pro is a DIFFERENT model and must survive the consolidation."""
    for lane in LANES:
        assert PRO in _lane_set(lane), lane
