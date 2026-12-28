#!/usr/bin/env python3
"""ADR-018: self-charge ledger."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "scripts" / "engine" / "src"
sys.path.insert(0, str(SRC))

import sell_ledger as sl  # noqa: E402


def _db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE api_calls (ts REAL, model TEXT, total_tokens INT, cost_usd REAL)")
    return con


def test_exposed_rate_markup_and_override():
    assert sl.exposed_rate("m", 1.0, {}) == 1.0 * (1.0 + sl.MARKUP)
    assert sl.exposed_rate("m", 1.0, {"m": 5.0}) == 5.0


def test_build_ledger_revenue_cost_margin(tmp_path):
    db = tmp_path / "u.db"
    con = _db(db)
    con.executemany("INSERT INTO api_calls VALUES (?,?,?,?)", [
        (100.0, "m", 1_000_000, 1.0),   # 1M tok, $1 cost → $1/M
        (101.0, "m", 1_000_000, 1.0),
        (102.0, "old", 5_000_000, 1.0),
    ])
    con.commit()
    con.close()
    led = sl.build_ledger(str(db), window_hours=24, now=200.0, overrides={})
    t = led["totals"]
    # m: 2M tok, cost $2 → exposed $1.30/M → rev $2.60, margin $0.60
    assert t["tokens"] == 7_000_000
    assert abs(t["cost_usd"] - 3.0) < 1e-6
    m = next(r for r in led["models"] if r["model"] == "m")
    assert abs(m["exposed_per_m"] - 1.3) < 1e-6
    assert abs(m["revenue_usd"] - 2.6) < 1e-6
    assert abs(m["margin_usd"] - 0.6) < 1e-6


def test_build_ledger_window_excludes_old(tmp_path):
    db = tmp_path / "u.db"
    con = _db(db)
    con.executemany("INSERT INTO api_calls VALUES (?,?,?,?)", [
        (10_000.0, "m", 1_000_000, 1.0),
        (100.0, "m", 1_000_000, 1.0),
    ])
    con.commit()
    con.close()
    led = sl.build_ledger(str(db), window_hours=1, now=10_000.0 + 60)
    assert led["totals"]["tokens"] == 1_000_000
