#!/usr/bin/env python3
"""Tests for scripts/monitors/peak_schedule_check.py (pr/peak-price-dispatch)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "monitors"))

import peak_schedule_check as psc  # type: ignore


DEEPSEEK_DOC = (
    "DeepSeek off-peak discount: peak hours are 01:00-04:00 and 06:00-10:00 (UTC) "
    "on weekdays; all other hours are billed at 50% off, including weekends and "
    "public holidays."
)
ZAI_DOC = "Peak hours are 14:00-18:00 (UTC+8). Requests cost 3x during peak."


def test_parse_time_windows_utc():
    assert psc.parse_time_windows_utc(DEEPSEEK_DOC) == [[1, 4], [6, 10]]
    assert psc.parse_time_windows_utc("no windows here") == []


def test_parse_offpeak_multiplier():
    assert psc.parse_offpeak_multiplier("50% off all other hours") == 0.5
    assert psc.parse_offpeak_multiplier("half price elsewhere") == 0.5
    assert psc.parse_offpeak_multiplier("no discount documented") is None


def test_parse_zai_peak():
    assert psc.parse_zai_peak(ZAI_DOC) == {
        "peak_windows_utc": [[6, 10]], "peak_mult": 3.0}


def test_parse_timor_holidays():
    payload = {"code": 0, "holiday": {
        "01-01": {"holiday": True, "name": "元旦", "date": "2026-01-01"},
        "02-15": {"holiday": False, "name": "春节前补班", "date": "2026-02-15"},
    }}
    assert psc.parse_timor_holidays(payload) == ["2026-01-01"]
    assert psc.parse_timor_holidays({}) == []


def test_update_schedule_reports_and_applies_changes():
    sched = {"providers": {
        "deepseek": {"peak_windows_utc": [[1, 4]], "offpeak_mult": 0.6,
                     "peak_mult": 1.0},
        "z.ai": {"peak_windows_utc": [[6, 10]], "peak_mult": 3.0},
    }}
    doc, changes = psc.update_schedule(DEEPSEEK_DOC, ZAI_DOC, schedule=sched)
    assert doc["providers"]["deepseek"]["peak_windows_utc"] == [[1, 4], [6, 10]]
    assert doc["providers"]["deepseek"]["offpeak_mult"] == 0.5
    assert any("offpeak_mult" in c for c in changes)
    assert doc["providers"]["z.ai"]["peak_windows_utc"] == [[6, 10]]
    assert "last_updated" in doc


def test_update_schedule_is_a_noop_when_unchanged():
    sched = {"providers": {
        "deepseek": {"peak_windows_utc": [[1, 4], [6, 10]], "offpeak_mult": 0.5},
        "z.ai": {"peak_windows_utc": [[6, 10]], "peak_mult": 3.0},
    }}
    _, changes = psc.update_schedule(DEEPSEEK_DOC, ZAI_DOC, schedule=sched)
    assert changes == []


def test_update_schedule_ignores_empty_parse_to_never_clobber():
    sched = {"providers": {"deepseek": {"peak_windows_utc": [[1, 4], [6, 10]],
                                         "offpeak_mult": 0.5}}}
    _, changes = psc.update_schedule("page layout changed, nothing parses", None,
                                     schedule=sched)
    assert changes == []
    assert sched["providers"]["deepseek"]["peak_windows_utc"] == [[1, 4], [6, 10]]


def test_update_holidays_merges_and_is_idempotent(tmp_path):
    f = tmp_path / "cn_holidays.json"
    f.write_text(json.dumps({"off_peak_dates": ["2026-01-01"]}))
    payload = {"holiday": {"05-01": {"holiday": True, "date": "2026-05-01"}}}
    assert psc.update_holidays(f, 2026, payload)          # added a date
    assert json.loads(f.read_text())["off_peak_dates"] == ["2026-01-01", "2026-05-01"]
    assert psc.update_holidays(f, 2026, payload) == []     # idempotent
    assert psc.update_holidays(f, 2026, {}) == []          # empty payload no-op
