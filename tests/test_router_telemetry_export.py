#!/usr/bin/env python3
"""Tests for the append-only proxy telemetry exporter (2026-10-12).

The central proxy's ~1.1 GB of SQLite telemetry must be preserved for version
control without committing the (bloating, secret-bearing) binary DBs. We export
append-only, secrets-stripped JSONL rows instead, so each commit adds only the
new lines and git deltas stay tiny.

Run: python3 -m pytest tests/test_router_telemetry_export.py -q
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import router_telemetry_export as exp  # noqa: E402


def _db(tmp_path: Path) -> Path:
    p = tmp_path / "zai_usage.db"
    c = sqlite3.connect(p)
    c.execute("create table daily_spend (day text, spend_usd real, api_key text)")
    c.execute("create table lane_health (lane text, healthy int)")
    c.executemany("insert into daily_spend values (?,?,?)",
                  [("2026-10-10", 1.5, "SECRET-A"),
                   ("2026-10-11", 2.5, "SECRET-B")])
    c.execute("insert into lane_health values ('zai', 1)")
    c.commit()
    c.close()
    return p


def test_export_appends_all_rows(tmp_path):
    db = _db(tmp_path)
    out = tmp_path / "telemetry"
    res = exp.export_db(db, out)
    assert res.get("daily_spend") == 2
    lines = (out / "daily_spend.jsonl").read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["spend_usd"] == 1.5


def test_secret_columns_are_stripped(tmp_path):
    db = _db(tmp_path)
    out = tmp_path / "telemetry"
    exp.export_db(db, out)
    row = json.loads((out / "daily_spend.jsonl").read_text().splitlines()[0])
    assert "api_key" not in row            # never export a key-like column
    assert "_rowid" in row                 # cursor present for append-only


def test_second_run_appends_only_new_rows(tmp_path):
    db = tmp_path / "zai_usage.db"
    c = sqlite3.connect(db)
    c.execute("create table daily_spend (day text, spend_usd real)")
    c.execute("insert into daily_spend values ('2026-10-10', 1.5)")
    c.commit()
    out = tmp_path / "telemetry"
    assert exp.export_db(db, out)["daily_spend"] == 1
    # a no-op re-run adds nothing
    assert exp.export_db(db, out).get("daily_spend", 0) == 0
    # one new row -> exactly one appended line
    c.execute("insert into daily_spend values ('2026-10-11', 2.0)")
    c.commit()
    c.close()
    assert exp.export_db(db, out)["daily_spend"] == 1
    lines = (out / "daily_spend.jsonl").read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[-1])["spend_usd"] == 2.0


def test_missing_db_is_soft(tmp_path):
    assert exp.export_db(tmp_path / "nope.db", tmp_path / "telemetry") == {}


def test_safe_columns_filters_secrets():
    cols = ["day", "api_key", "auth_token", "nsec", "spend_usd", "password",
            "key_name", "private_key"]
    safe = exp.safe_columns(cols)
    assert "api_key" not in safe
    assert "auth_token" not in safe
    assert "nsec" not in safe
    assert "password" not in safe
    assert "private_key" not in safe
    assert "key_name" in safe              # a name, not a secret
    assert "spend_usd" in safe
