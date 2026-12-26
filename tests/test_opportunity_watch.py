#!/usr/bin/env python3
"""ADR-016 §32.8: cheaper-lane / activation opportunity hints."""
from __future__ import annotations

import sys
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))

import opportunity_watch as ow  # noqa: E402


def test_find_flags_materially_cheaper_reachable():
    rates = {"paid": 1.0, "cheap": 0.5, "mid": 0.8}
    hints = ow.find_opportunities(rates, paying_rate=1.0, unhealthy={"dead"},
                                  threshold=0.7)
    names = [h["provider"] for h in hints]
    assert "cheap" in names
    assert "mid" not in names  # 0.8 > 0.7 cutoff
    assert "paid" not in names


def test_find_marks_unhealthy_as_activate():
    rates = {"dead": 0.01, "paid": 1.0}
    hints = ow.find_opportunities(rates, paying_rate=1.0, unhealthy={"dead"})
    assert hints[0]["provider"] == "dead"
    assert hints[0]["kind"] == "activate"


def test_find_skips_inf_and_zero():
    rates = {"a": float("inf"), "b": 0.0, "paid": 1.0}
    assert ow.find_opportunities(rates, paying_rate=1.0) == []


def test_find_no_paying_rate_is_empty():
    assert ow.find_opportunities({"x": 0.5}, paying_rate=None) == []


def test_collect_writes_hints(tmp_path):
    pricing = tmp_path / "kalman_pricing.json"
    pricing.write_text('{"providers": {"paid": {"effective_rate_per_m": 1.0},'
                       ' "cheap": {"effective_rate_per_m": 0.4}}}')
    probe = tmp_path / "provider_probe.json"
    probe.write_text('{"cheap": {"healthy": true}}')
    out = tmp_path / "hints.json"
    res = ow.collect(pricing_path=pricing, probe_path=probe, out_path=out)
    assert res["paying_rate_per_m"] == 1.0
    assert any(h["provider"] == "cheap" for h in res["opportunities"])
    assert out.exists()
