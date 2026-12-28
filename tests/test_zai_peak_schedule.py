#!/usr/bin/env python3
"""z.ai peak is schedule-sourced, not hardcoded (2026-10-12).

The z.ai quota peak (Beijing 14:00-18:00 = UTC 06:00-10:00, 3x burn) is now read
from state/fleet/peak_schedule.json via peak_schedule.peak_factor("z.ai") — the
SAME source of truth DeepSeek uses — instead of hardcoded (6,10)/3.0 literals in
zai_proxy / model_matrix / flat_router. These tests pin both the pure behaviour
and the absence of the old literals in the routing path.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "engine"))

import peak_schedule  # noqa: E402

SCHED = {
    "z.ai": {
        "peak_windows_utc": [[6, 10]], "days": "mon-sun",
        "peak_mult": 3.0, "offpeak_mult": 1.0,
    },
    "deepseek": {
        "peak_windows_utc": [[1, 4], [6, 10]], "days": "mon-fri",
        "peak_mult": 1.0, "offpeak_mult": 0.5, "base_rate_per_m": 0.14,
    },
}
# 2026-10-12 is a Monday.
MON_PEAK = datetime(2026, 10, 12, 7, tzinfo=timezone.utc).timestamp()
MON_MID = datetime(2026, 10, 12, 12, tzinfo=timezone.utc).timestamp()
SAT_PEAK = datetime(2026, 10, 17, 2, tzinfo=timezone.utc).timestamp()  # Saturday


def _pf(provider, ts):
    return peak_schedule.peak_factor(provider, ts, schedule=SCHED, holidays=set())


def _ip(provider, ts):
    return peak_schedule.is_peak(provider, ts, schedule=SCHED, holidays=set())


def test_zai_peak_multiplier_and_windows():
    assert _ip("z.ai", MON_PEAK) is True
    assert _pf("z.ai", MON_PEAK) == 3.0
    assert _ip("z.ai", MON_MID) is False
    assert _pf("z.ai", MON_MID) == 1.0


def test_zai_window_and_mult_helper():
    win, mult = peak_schedule.peak_window_and_mult("z.ai", schedule=SCHED)
    assert win == (6, 10)
    assert mult == 3.0


def test_deepseek_offpeak_still_schedule_driven():
    # Monday 07:00 is deepseek PEAK -> full price.
    assert _ip("deepseek", MON_PEAK) is True
    assert _pf("deepseek", MON_PEAK) == 1.0
    # Monday midday is off-peak -> 0.5x.
    assert _pf("deepseek", MON_MID) == 0.5
    # Weekend is off-peak even inside a peak window.
    assert _ip("deepseek", SAT_PEAK) is False
    assert _pf("deepseek", SAT_PEAK) == 0.5


def test_unknown_provider_is_inert():
    assert _pf("nope", MON_PEAK) == 1.0
    assert _ip("nope", MON_PEAK) is False


# ── Guard: the old hardcoded z.ai literals must not return ──────────────────
def test_no_hardcoded_zai_peak_in_routing_path():
    zai = (ROOT / "scripts" / "engine" / "zai_proxy.py").read_text()
    assert "peak_mult = 3.0 if peak else 1.0" not in zai
    assert "_PEAK_HOURS_UTC = {6, 7, 8, 9, 10}" not in zai
    assert "_zai_peak_schedule()" in zai
    assert "_zai_peak_window_mult()" in zai


def test_flat_router_drops_legacy_offpeak_globals():
    fr = (ROOT / "scripts" / "engine" / "flat_router.py").read_text()
    assert "_OFF_PEAK_HOURS =" not in fr
    assert "OFF_PEAK_FACTOR = 0.5" not in fr
    # z.ai schedule alias is wired.
    assert '_ZAI_SCHEDULE_KEY = "z.ai"' in fr
