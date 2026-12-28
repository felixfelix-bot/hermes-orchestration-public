#!/usr/bin/env python3
"""Kev remote cost guard (<1% share, fail-closed, kill switch, daily cap)."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import kev_cost_guard as g  # noqa: E402
import kev_decisions as kd  # noqa: E402


def _db(path: Path, total_cost: float):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE api_calls (ts REAL, cost_usd REAL)")
    con.execute("INSERT INTO api_calls VALUES (?,?)", (1000.0, total_cost))
    con.commit()
    con.close()


def _log(path: Path, cost: float, ts: float = 1000.0):
    p = path
    p.write_text('{"ts": %s, "cost_usd": %s}\n' % (ts, cost))


def _cfg(tmp_path, **over):
    cfg = {"max_remote_cost_share": 0.01, "window_hours": 24,
           "max_remote_daily_usd": 0.50, "fail_closed": True,
           "kill_switch_file": str(tmp_path / "kill"),
           "remote_spend_log": str(tmp_path / "spend.jsonl"),
           "usage_db": str(tmp_path / "usage.db"),
           "openrouter_rate_usd_per_m_input": 0.042}
    cfg.update(over)
    return {"cost_guard": cfg}


def test_below_one_percent_allowed(tmp_path):
    db = tmp_path / "usage.db"; log = tmp_path / "spend.jsonl"
    _db(db, 10.0); _log(log, 0.05)  # 0.5%
    cfg = _cfg(tmp_path)
    ok, reason, stats = g.check_remote_allowed(now=2000.0, cfg=cfg)
    assert ok is True and reason == "ok"
    assert stats["kev_remote_share"] == 0.005


def test_at_or_above_one_percent_blocked(tmp_path):
    db = tmp_path / "usage.db"; log = tmp_path / "spend.jsonl"
    _db(db, 10.0); _log(log, 0.10)  # exactly 1% -> block
    ok, reason, _ = g.check_remote_allowed(now=2000.0, cfg=_cfg(tmp_path))
    assert ok is False and reason == "share_exceeded"


def test_missing_total_spend_fails_closed(tmp_path):
    cfg = _cfg(tmp_path)
    ok, reason, _ = g.check_remote_allowed(now=2000.0, cfg=cfg)
    assert ok is False and reason == "no_total_spend_evidence"


def test_kill_switch_blocks(tmp_path):
    db = tmp_path / "usage.db"; log = tmp_path / "spend.jsonl"
    _db(db, 100.0); _log(log, 0.01)
    (tmp_path / "kill").write_text("1")
    ok, reason, _ = g.check_remote_allowed(now=2000.0, cfg=_cfg(tmp_path))
    assert ok is False and reason == "kill_switch"


def test_daily_cap_blocks(tmp_path):
    db = tmp_path / "usage.db"; log = tmp_path / "spend.jsonl"
    _db(db, 10_000.0); _log(log, 0.60)
    ok, reason, _ = g.check_remote_allowed(now=2000.0, cfg=_cfg(tmp_path))
    assert ok is False and reason == "daily_cap"


def test_record_spend_and_guard_integration(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"; log = tmp_path / "spend.jsonl"
    _db(db, 4.0)
    cfg = _cfg(tmp_path)
    cost = g.record_remote_spend({"input_tokens": 1_000_000}, cfg=cfg, now=2000.0)
    assert cost == 0.042
    assert log.is_file()
    ok, reason, stats = g.check_remote_allowed(now=2000.0, cfg=cfg)
    assert ok is False and reason == "share_exceeded"
    assert stats["kev_remote_usd"] == 0.042


def test_remote_decide_guard_blocks_network(tmp_path, monkeypatch):
    monkeypatch.setenv("KEV_BACKENDS_CONFIG", str(tmp_path / "missing.yaml"))
    monkeypatch.setenv("HERMES_USAGE_DB", str(tmp_path / "no.db"))
    monkeypatch.setattr(kd, "api_key", lambda: "test-key")
    called = []
    monkeypatch.setattr(kd.urllib.request, "urlopen",
                        lambda *a, **k: called.append(1))
    assert kd.decide({"x": 1}, {"q": {"type": "noul"}}) is None
    assert called == []


def test_classify_card_prefers_local_backend(monkeypatch):
    monkeypatch.setattr(kd, "decide_local", lambda *a, **k: {
        "model": "kev-latest",
        "answers": {"task_class": {"choice": "coding", "confidence": 0.9},
                    "risk": {"choice": "code"},
                    "review_required": {"noul": 0.2},
                    "batch_eligible": {"noul": 0.9}},
    })
    called = []
    monkeypatch.setattr(kd, "decide", lambda *a, **k: called.append(1) or None)
    out = kd.classify_card({"title": "Fix parser", "body": "code"},
                           {"kev_deterministic_gate": 0,
                            "kev_local_enabled": True,
                            "kev_remote_enabled": False})
    assert called == []
    assert out and out["task_class"] == "coding" and out["classifier"] == "kev"
