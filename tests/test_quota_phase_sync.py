#!/usr/bin/env python3
"""ADR-017: quota-window phase-sync (anchored windows + learned anchors).

Run:
  /usr/bin/python3 -m pytest tests/test_quota_phase_sync.py -q
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE / "src"))

import quota_clock  # noqa: E402
import ollama_quota_tracker as oqt  # noqa: E402


SESSION = quota_clock._WINDOW_DURATIONS_S["session"]


# ── anchor learning ──────────────────────────────────────────────────────────

def test_observe_usage_detects_reset_and_aligns_window(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", True)
    now = 1_000_000.0
    assert quota_clock.observe_usage("ollama_cloud", "session", 0.90, now) is False
    # usage collapsed → the FIRST low sample only marks it pending (a glitch and
    # a reset both land near zero; a glitch does not persist) ...
    assert quota_clock.observe_usage("ollama_cloud", "session", 0.05, now + 60) is False
    # ... the CONFIRMING low sample is what registers the reset at ~now+60.
    assert quota_clock.observe_usage("ollama_cloud", "session", 0.05, now + 120) is True
    ws = quota_clock.window_start("ollama_cloud", "session", now + 180)
    assert abs(ws - (now + 60)) < 1e-6, ws


def test_observe_usage_no_drop_does_not_register(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", True)
    assert quota_clock.observe_usage("p", "weekly", 0.4, 100.0) is False
    assert quota_clock.observe_usage("p", "weekly", 0.55, 200.0) is False
    # no anchor → rolling fallback (now - duration)
    ws = quota_clock.window_start("p", "weekly", 1_000_000.0)
    assert abs(ws - (1_000_000.0 - quota_clock._WINDOW_DURATIONS_S["weekly"])) < 1e-6


def test_observe_usage_ignores_near_zero_noise(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", True)
    assert quota_clock.observe_usage("p", "session", 0.05, 1.0) is False
    assert quota_clock.observe_usage("p", "session", 0.01, 2.0) is False


def test_observe_usage_disabled_does_not_anchor(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", False)
    assert quota_clock.observe_usage("p", "session", 0.9, 1.0) is False
    assert quota_clock.observe_usage("p", "session", 0.05, 2.0) is False
    assert quota_clock.next_reset("p", "session") is None


# ── anchored token counting ──────────────────────────────────────────────────

def _db(path):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE api_calls (key_name TEXT, ts REAL, total_tokens INTEGER)")
    return con


def test_query_cumulative_tokens_anchored_cutoff(tmp_path):
    db = tmp_path / "u.db"
    con = _db(db)
    con.executemany(
        "INSERT INTO api_calls VALUES (?,?,?)",
        [("k", 100.0, 10), ("k", 250.0, 20), ("k", 450.0, 30), ("other", 300.0, 99)])
    con.commit()
    con.close()
    # rolling default: last 100s
    assert oqt.query_cumulative_tokens(str(db), key_name="k", window_s=100, now=500.0) == 30
    # anchored: window starts at 200 → rows at 250 and 400
    assert oqt.query_cumulative_tokens(
        str(db), key_name="k", window_s=100, now=500.0, window_start_ts=200.0) == 50


def test_get_quota_status_uses_anchor(tmp_path, monkeypatch):
    db = tmp_path / "u.db"
    con = _db(db)
    con.executemany(
        "INSERT INTO api_calls VALUES (?,?,?)",
        [("ollama_cloud", 100.0, 5_000_000), ("ollama_cloud", 400.0, 7_000_000)])
    con.commit()
    con.close()
    now = 1000.0
    # Force the anchored session start to 300 → only the 7M row counts.
    monkeypatch.setattr(quota_clock, "window_start",
                        lambda provider, kind, n=None: 300.0)
    monkeypatch.setattr(quota_clock, "observe_usage",
                        lambda *a, **k: False)
    st = oqt.get_quota_status(str(db), now=now, key_name="ollama_cloud")
    assert st["session_tokens"] == 7_000_000, st


def test_get_quota_status_rolling_when_no_anchor(tmp_path, monkeypatch):
    db = tmp_path / "u.db"
    con = _db(db)
    con.executemany(
        "INSERT INTO api_calls VALUES (?,?,?)",
        [("ollama_cloud", 100.0, 5_000_000), ("ollama_cloud", 400.0, 7_000_000)])
    con.commit()
    con.close()
    now = 460.0  # rolling session window = now-18000 < 0 → both rows count
    monkeypatch.setattr(quota_clock, "window_start",
                        lambda provider, kind, n=None: -1e9)
    monkeypatch.setattr(quota_clock, "observe_usage", lambda *a, **k: False)
    st = oqt.get_quota_status(str(db), now=now, key_name="ollama_cloud")
    assert st["session_tokens"] == 12_000_000, st


# ── a bogus near-zero SAMPLE must never be learned as a reset ───────────────
# 2026-11-13: quota_clock_state.json held weekly_last_used = 1.2e-08 for
# ollama_cloud. The old rule required only `used < prev * (1 - drop_frac)`, so a
# transient ~0 reading was recorded as a real reset and set
# weekly_anchor_ts = now + 7d. The window then "started" 0.1 h ago, every later
# count returned a few dozen tokens, and the lane reported regime=included at
# 0% while the real weekly pool sat at 60% and the monthly at 142% — routing
# trusted an exhausted lane.
def test_glitch_to_near_zero_is_not_a_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", True)
    now = 1_000_000.0
    assert quota_clock.observe_usage("ollama_cloud", "weekly", 0.6037, now) is False
    # A glitch: the fraction collapses to ~0 but the pool did NOT reset.
    assert quota_clock.observe_usage("ollama_cloud", "weekly", 1.2e-08, now + 60) is False
    state = quota_clock._load_state()
    assert "weekly_anchor_ts" not in state["ollama_cloud"], (
        "a glitch sample was learned as a reset anchor"
    )
    # ... and the high-water mark survived, so a REAL reset is still detectable.
    assert state["ollama_cloud"]["weekly_last_used"] >= 0.6037
    assert quota_clock.observe_usage("ollama_cloud", "weekly", 0.0, now + 120) is True


def test_real_reset_to_zero_registers_with_confirmation(tmp_path, monkeypatch):
    """A genuine reset IS learned — on the second low sample, not the first.

    2026-11-13: "a hard zero registers immediately" was wrong. A bogus anchor
    also yields zeros on every read, so self-confirmation made the corrupt state
    permanent (anchor -> now+7d -> count ~0 -> zero confirms -> anchor advances
    again; observed live at 0.05% reported vs 60% actual). No single sample may
    confirm; persistence across two reads is the evidence. The anchor is still
    timestamped at the FIRST low observation, so reset accuracy is preserved —
    only the moment of learning moves.
    """
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", True)
    now = 1_000_000.0
    quota_clock.observe_usage("ollama_cloud", "weekly", 1.02, now)   # over-consumed
    assert quota_clock.observe_usage("ollama_cloud", "weekly", 0.0, now + 3600) is False
    assert quota_clock.observe_usage("ollama_cloud", "weekly", 0.0, now + 7200) is True
    state = quota_clock._load_state()
    assert state["ollama_cloud"]["weekly_anchor_source"] == "observed_reset"
    # Anchored at the FIRST zero (now+3600), not at the confirming sample.
    assert state["ollama_cloud"]["weekly_anchor_ts"] == now + 3600 + quota_clock._WINDOW_DURATIONS_S["weekly"]


def test_partial_dip_above_floor_is_not_a_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(quota_clock, "_STATE_PATH", tmp_path / "qc.json")
    monkeypatch.setattr(quota_clock, "_ENABLED", True)
    now = 1_000_000.0
    quota_clock.observe_usage("ollama_cloud", "weekly", 0.80, now)
    # 0.80 -> 0.30 is a big drop but not a reset (the window persists).
    assert quota_clock.observe_usage("ollama_cloud", "weekly", 0.30, now + 60) is False
    state = quota_clock._load_state()
    assert "weekly_anchor_ts" not in state["ollama_cloud"]
    assert state["ollama_cloud"]["weekly_last_used"] == 0.80
