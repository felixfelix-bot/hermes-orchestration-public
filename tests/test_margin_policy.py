#!/usr/bin/env python3
"""Tests for the Phase-K margin policy (margin_layer.py).

Policy: announced price has a HARD gross-margin floor (cost/(1-margin_min)) and
undercuts the cheapest competitor by `undercut_epsilon` whenever the floor
allows; otherwise it holds at the floor and flags `cannot_undercut`.
"""
from __future__ import annotations

import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))

from src.margin_layer import margin_floor, compute_optimal_price, announce_price  # noqa: E402

MARGIN = 0.30
EPS = 0.005


def test_margin_floor_math():
    assert abs(margin_floor(0.1382, MARGIN) - 0.1382 / 0.70) < 1e-12
    assert margin_floor(0.0, MARGIN) == 0.0
    assert margin_floor(0.1382, 0.0) == 0.0


def test_undercut_when_floor_allows():
    r = announce_price(1.0, -0.5, 0.1382, [0.50], margin_min=MARGIN, undercut_epsilon=EPS)
    assert r["cannot_undercut"] is False
    assert r["price"] <= r["cap"] + 1e-9          # at/under the competitor cap
    assert r["price"] >= r["floor"] - 1e-9        # never below the margin floor
    assert r["margin"] >= MARGIN - 1e-9


def test_hold_at_floor_when_infeasible():
    r = announce_price(1.0, -0.5, 0.1382, [0.16], margin_min=MARGIN, undercut_epsilon=EPS)
    assert r["cannot_undercut"] is True
    assert abs(r["price"] - r["floor"]) < 1e-9    # held at the floor, not the cap
    assert r["margin"] >= MARGIN - 1e-9


def test_floor_disabled_leaves_price_competitor_capped():
    r = announce_price(1.0, -0.5, 0.1382, [0.50], margin_min=0.0)
    assert r["floor"] == 0.0
    assert r["price"] <= 0.50 + 1e-9


def test_margin_never_below_min_across_grid():
    for cost in (0.05, 0.1382, 0.22):
        for comp in (0.10, 0.20, 0.50, 1.00):
            r = announce_price(1.0, -0.5, cost, [comp], margin_min=MARGIN, undercut_epsilon=EPS)
            if r["price"] > 0:
                assert r["margin"] >= MARGIN - 1e-9, (cost, comp, r)


def test_config_driven_margin():
    # A higher margin_min must not lower the floor.
    lo = announce_price(1.0, -0.5, 0.14, [0.30], margin_min=0.10)["floor"]
    hi = announce_price(1.0, -0.5, 0.14, [0.30], margin_min=0.40)["floor"]
    assert hi > lo and compute_optimal_price(1.0, -0.5, 0.14, [0.30], margin_min=0.40) >= hi - 1e-9
