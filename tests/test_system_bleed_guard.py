"""Tests for scripts/monitors/system-bleed-guard.py.

2026-10-11 (pr/market-router-consolidation): the guard cuts off WASTE, not
spend. There is NO daily dollar ceiling; the enforcing signals are the
outcome-relative efficiency ratio (spend per completed unit) and context bloat,
and burn rate is ADVISORY (reported, never freezes). These tests replace the
removed daily-cap coverage.
"""
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "bleed_guard", ROOT / "scripts" / "monitors" / "system-bleed-guard.py")
bg = importlib.util.module_from_spec(spec)
sys.modules["bleed_guard"] = bg
spec.loader.exec_module(bg)


# ── efficiency / waste_ratio brake (Phase 3.3, t_0b25ccf3) ───────────────────
def _fleet_health(tmp_path, monkeypatch, ts, waste_ratio, reason="spend vs output"):
    import time
    bot = tmp_path / "bot"
    bot.mkdir(exist_ok=True)
    (bot / "fleet_health.json").write_text(json.dumps({
        "ts": (time.time() if ts is None else ts),
        "waste_ratio": waste_ratio,
        "waste_reason": reason,
    }))
    monkeypatch.setattr(bg, "BOT", bot)


def test_efficiency_breaches_when_waste_ratio_is_high(tmp_path, monkeypatch):
    _fleet_health(tmp_path, monkeypatch, ts=None, waste_ratio=4.5)
    monkeypatch.setattr(bg, "EFF_WASTE_RATIO", 3.0)
    breached, detail = bg._check_efficiency()
    assert breached
    assert "waste_ratio=4.50" in detail


def test_efficiency_ok_when_waste_ratio_is_low(tmp_path, monkeypatch):
    _fleet_health(tmp_path, monkeypatch, ts=None, waste_ratio=1.2)
    monkeypatch.setattr(bg, "EFF_WASTE_RATIO", 3.0)
    breached, _ = bg._check_efficiency()
    assert not breached


def test_efficiency_stale_signal_is_a_noop(tmp_path, monkeypatch):
    """A dead sensor must never wedge (or falsely fire) the guard."""
    import time
    _fleet_health(tmp_path, monkeypatch, ts=time.time() - 4000, waste_ratio=9.9)
    monkeypatch.setattr(bg, "EFF_WASTE_RATIO", 3.0)
    breached, detail = bg._check_efficiency()
    assert not breached
    assert "stale" in detail


def test_efficiency_missing_signal_is_a_noop(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "BOT", tmp_path / "bot-missing")
    monkeypatch.setattr(bg, "EFF_WASTE_RATIO", 3.0)
    breached, detail = bg._check_efficiency()
    assert not breached
    assert "no fleet_health" in detail


# ── context bloat (now an ENFORCING signal) ──────────────────────────────────
def _db_with_prompts(tmp_path, prompts):
    import time
    db = tmp_path / "usage.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE api_calls (ts REAL, prompt_tokens INTEGER)")
    now = time.time()
    conn.executemany("INSERT INTO api_calls VALUES (?,?)",
                     [(now - 5, p) for p in prompts])
    conn.commit()
    conn.close()
    return db


def test_bloat_breaches_above_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "USAGE_DB", _db_with_prompts(
        tmp_path, [200_000, 260_000, 180_000, 210_000, 240_000]))
    monkeypatch.setattr(bg, "BLOAT_PROMPT_TOKENS", 150_000)
    conn = bg._usagedb()
    try:
        breached, detail = bg._check_bloat(conn)
    finally:
        conn.close()
    assert breached
    assert "k tokens/call" in detail


def test_bloat_ok_below_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "USAGE_DB", _db_with_prompts(
        tmp_path, [40_000, 55_000, 30_000, 48_000, 52_000]))
    monkeypatch.setattr(bg, "BLOAT_PROMPT_TOKENS", 150_000)
    conn = bg._usagedb()
    try:
        breached, _ = bg._check_bloat(conn)
    finally:
        conn.close()
    assert not breached


# ── burn is ADVISORY only ────────────────────────────────────────────────────
def test_burn_uses_realmoney_cap(tmp_path, monkeypatch):
    """The burn detector still reports a burst (advisory)."""
    monkeypatch.setattr(bg, "BURN_SPEND_PER_HOUR", 2.0)
    monkeypatch.setattr(bg, "BURN_TOKENS_PER_HOUR", 10 ** 12)
    monkeypatch.setattr(bg, "BURN_WINDOW_S", 3600)
    db = tmp_path / "usage.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE api_calls (ts REAL, total_tokens INTEGER, cost_usd REAL)"
    )
    import time
    conn.execute("INSERT INTO api_calls VALUES (?,?,?)", (time.time() - 10, 5, 3.0))
    conn.commit()
    monkeypatch.setattr(bg, "USAGE_DB", db)
    c = bg._usagedb()
    try:
        breached, detail = bg._check_burn(c)
    finally:
        c.close()
    assert breached
    assert "$3.00/hr" in detail


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "ESTOP", tmp_path / "ESTOP")
    monkeypatch.setattr(bg, "DISPATCH_FROZEN", tmp_path / ".dispatch_frozen")
    monkeypatch.setattr(bg, "QUARANTINE", tmp_path / ".fleet_quarantine")
    monkeypatch.setattr(bg, "OPERATOR_HOLD", tmp_path / ".spend_hold")
    monkeypatch.setattr(bg, "STATE_FILE", tmp_path / "bleed_guard_state.json")
    monkeypatch.setattr(bg, "USAGE_DB", tmp_path / "zai_usage.db")
    monkeypatch.setattr(bg, "BOT", tmp_path / "bot")
    monkeypatch.setattr(bg, "_read_config_max_in_progress", lambda: 3)


def _all_clear(monkeypatch):
    monkeypatch.setattr(bg, "_check_burn", lambda c: (False, "burn ok"))
    monkeypatch.setattr(bg, "_check_runaway", lambda m: (False, "runaway ok"))
    monkeypatch.setattr(bg, "_check_thrashing", lambda: (False, "thrash ok"))
    monkeypatch.setattr(bg, "_check_efficiency", lambda: (False, "efficiency ok"))
    monkeypatch.setattr(bg, "_check_bloat", lambda c: (False, "bloat ok"))


def test_burn_alone_does_not_freeze(tmp_path, monkeypatch):
    """A burn burst (advisory) must NOT engage the freeze."""
    _isolate(tmp_path, monkeypatch)
    _all_clear(monkeypatch)
    monkeypatch.setattr(bg, "_check_burn", lambda c: (True, "99M tok/hr, $9.00/hr"))
    bg.scan(mode="enforce")
    assert not bg.ESTOP.exists()
    assert not bg._is_frozen()
    state = json.loads(bg.STATE_FILE.read_text())
    assert "daily" not in state["last_detectors"]


def test_bloat_alone_freezes(tmp_path, monkeypatch):
    """Context bloat is an enforcing signal → soft freeze on first breach."""
    _isolate(tmp_path, monkeypatch)
    _all_clear(monkeypatch)
    monkeypatch.setattr(bg, "_check_bloat", lambda c: (True, "avg prompt 260k tokens/call (8 calls/1h)"))
    bg.scan(mode="enforce")
    assert bg.ESTOP.exists()
    assert bg._is_frozen()


def test_operator_hold_reflects_sentinel(tmp_path, monkeypatch):
    hold = tmp_path / ".spend_hold"
    monkeypatch.setattr(bg, "OPERATOR_HOLD", hold)
    assert bg._is_operator_hold() is False
    hold.write_text("{}")
    assert bg._is_operator_hold() is True
