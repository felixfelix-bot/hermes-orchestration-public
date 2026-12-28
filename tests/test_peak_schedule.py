#!/usr/bin/env python3
"""Tests for the provider time-of-day peak schedule (pr/peak-price-dispatch).

DeepSeek: peak Mon-Fri 01:00-04:00 & 06:00-10:00 UTC (mult 1.0); off-peak (0.5)
everywhere else + weekends + CN public holidays (+ adjusted working days, which
are weekends). z.ai: peak 06:00-10:00 UTC every day (3.0).
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "engine"))

import peak_schedule as ps  # type: ignore

DEEPSEEK = {
    "deepseek": {
        "peak_windows_utc": [[1, 4], [6, 10]],
        "days": "mon-fri",
        "peak_mult": 1.0,
        "offpeak_mult": 0.5,
        "base_rate_per_m": 0.14,
    },
    "ours": {
        "peak_windows_utc": [[6, 10]],
        "days": "mon-sun",
        "peak_mult": 3.0,
        "offpeak_mult": 1.0,
    },
}


def _epoch(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp()


def _f(provider, y, m, d, hh, holidays=frozenset()):
    return ps.peak_factor(provider, _epoch(y, m, d, hh),
                          schedule=DEEPSEEK, holidays=holidays)


# 2026-10-12 is a Monday; 2026-10-10 a Saturday.
def test_deepseek_weekday_peak_windows():
    assert _f("deepseek", 2026, 10, 12, 1) == 1.0     # 01:00 peak
    assert _f("deepseek", 2026, 10, 12, 2) == 1.0
    assert _f("deepseek", 2026, 10, 12, 4) == 1.0     # inclusive end
    assert _f("deepseek", 2026, 10, 12, 6) == 1.0
    assert _f("deepseek", 2026, 10, 12, 10) == 1.0    # inclusive end


def test_deepseek_weekday_offpeak():
    assert _f("deepseek", 2026, 10, 12, 0) == 0.5     # before first window
    assert _f("deepseek", 2026, 10, 12, 5) == 0.5     # between windows
    assert _f("deepseek", 2026, 10, 12, 11) == 0.5    # after
    assert _f("deepseek", 2026, 10, 12, 23) == 0.5


def test_deepseek_weekend_is_offpeak():
    # Saturday/Sunday at a would-be peak hour -> off-peak.
    assert _f("deepseek", 2026, 10, 10, 2) == 0.5
    assert _f("deepseek", 2026, 10, 11, 8) == 0.5


def test_deepseek_public_holiday_is_offpeak():
    # A weekday in the holiday list is off-peak even inside a peak window.
    hol = {"2026-10-12"}
    assert _f("deepseek", 2026, 10, 12, 2, holidays=hol) == 0.5


def test_zai_peak_and_offpeak():
    # z.ai: every day, 06:00-10:00 UTC -> 3.0; else 1.0.
    assert _f("ours", 2026, 10, 12, 8) == 3.0
    assert _f("ours", 2026, 10, 12, 12) == 1.0
    assert _f("ours", 2026, 10, 10, 8) == 3.0        # weekend still peak


def test_unknown_provider_is_inert():
    assert _f("openrouter", 2026, 10, 12, 2) == 1.0
    assert ps.peak_factor("nope", _epoch(2026, 10, 12, 2), schedule={}) == 1.0


def test_peak_base_rate_declared_and_absent():
    assert ps.peak_base_rate("deepseek", schedule=DEEPSEEK) == 0.14
    assert ps.peak_base_rate("ours", schedule=DEEPSEEK) is None


# ── integration: the router price reflects the factor ────────────────────────
# Load the REPO flat_router explicitly: the module's path bootstrap can otherwise
# resolve `import flat_router` to a deployed copy (which may lag this change)
# depending on test order.
_REPO_FR = None


def _repo_flat_router():
    global _REPO_FR
    if _REPO_FR is None:
        import importlib.util
        path = ROOT / "scripts" / "engine" / "flat_router.py"
        spec = importlib.util.spec_from_file_location("repo_flat_router_peak", str(path))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["repo_flat_router_peak"] = mod
        spec.loader.exec_module(mod)
        _REPO_FR = mod
    return _REPO_FR


def test_compute_effective_price_applies_peak_factor(monkeypatch):
    fr = _repo_flat_router()
    monkeypatch.setattr(fr, "_peak_factor", lambda p: 0.5, raising=False)
    monkeypatch.setattr(fr, "_peak_schedule_base_rate", lambda p: 0.14, raising=False)
    # T5: the declared PEAK base (0.14) drives the price — not the passed rate —
    # so off-peak is exactly half the peak list rate.
    assert fr.compute_effective_price("deepseek", 0.05) == pytest.approx(0.07)

    monkeypatch.setattr(fr, "_peak_factor", lambda p: 1.0, raising=False)
    assert fr.compute_effective_price("deepseek", 0.05) == pytest.approx(0.14)


def test_compute_effective_price_other_providers_unchanged(monkeypatch):
    fr = _repo_flat_router()
    # A provider with no schedule entry is untouched (factor 1.0, no base override).
    monkeypatch.setattr(fr, "_peak_factor", lambda p: 1.0, raising=False)
    monkeypatch.setattr(fr, "_peak_schedule_base_rate", lambda p: None, raising=False)
    assert fr.compute_effective_price("openrouter", 0.36) == pytest.approx(0.36)
