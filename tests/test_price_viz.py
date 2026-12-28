#!/usr/bin/env python3
"""Tests for price_viz.compute_bubble_points (measured price bubbles)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
spec = importlib.util.spec_from_file_location("price_viz", HERE / "price_viz.py")
pv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pv)


def test_measured_uses_realized_median():
    realized = {"ours": [(1, 0.002), (2, 0.004), (3, 0.003)]}  # median 0.003
    quota = {"ours": 1.0}
    tokens = {"ours": 1000.0}
    pts = {p["provider"]: p for p in pv.compute_bubble_points(realized, quota, tokens)}
    assert pts["ours"]["measured"] is True
    assert pts["ours"]["y"] == 0.003       # measured median, not the seed rate
    assert pts["ours"]["x"] == 100.0


def test_unmeasured_falls_back_to_seed():
    pts = {p["provider"]: p for p in pv.compute_bubble_points({}, {}, {})}
    p = pts["ours"]
    assert p["measured"] is False
    assert p["y"] == pv.SEED_RATES.get("ours", 1.0)
    assert p["size"] == 30.0


def test_token_volume_scales_bubble():
    # relative sizing: with two lanes, the smaller token volume -> smaller bubble
    pts = {p["provider"]: p for p in pv.compute_bubble_points(
        {}, {}, {"ours": 10.0, "friend": 100000.0})}
    assert pts["friend"]["size"] > pts["ours"]["size"] > 30.0


def test_bubble_helpers_exist():
    assert hasattr(pv, "render_price_bubbles")
    assert hasattr(pv, "load_provider_tokens")
