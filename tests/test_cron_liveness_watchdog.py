#!/usr/bin/env python3
"""Regression: cron_liveness_watchdog flags claimed-not-started + dead runs."""
from __future__ import annotations

import importlib.util
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
WL = Path(os.environ.get("WL_PATH", HERE.parent / "scripts" / "fleet" / "cron_liveness_watchdog.py"))

SCHEMA = """
CREATE TABLE executions (
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, source TEXT NOT NULL,
  process_id TEXT NOT NULL, pid INTEGER NOT NULL, process_started_at INTEGER,
  status TEXT NOT NULL, claimed_at TEXT NOT NULL, started_at TEXT,
  finished_at TEXT, error TEXT
)
"""


def _load():
    spec = importlib.util.spec_from_file_location("cron_liveness_under_test", WL)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _db(tmp_path):
    p = tmp_path / "executions.db"
    c = sqlite3.connect(p)
    c.execute(SCHEMA)
    c.commit()
    c.close()
    return p


def _iso(dt):
    return dt.isoformat()


def test_claimed_not_started_flagged(tmp_path):
    mod = _load()
    db = _db(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(seconds=600)
    c = sqlite3.connect(db)
    c.execute(
        "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,started_at)"
        " VALUES ('e1','job1','builtin','p',1,'claimed',?,NULL)",
        (_iso(old),),
    )
    c.commit()
    c.close()
    findings = mod.evaluate(db, max_claim_age_s=300)
    assert any(f["key"] == "claimed_not_started" for f in findings), findings


def test_recent_claim_not_flagged(tmp_path):
    mod = _load()
    db = _db(tmp_path)
    recent = datetime.now(timezone.utc) - timedelta(seconds=5)
    c = sqlite3.connect(db)
    c.execute(
        "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,started_at)"
        " VALUES ('e2','job2','builtin','p',1,'claimed',?,NULL)",
        (_iso(recent),),
    )
    c.commit()
    c.close()
    assert mod.evaluate(db, max_claim_age_s=300) == []


def test_dead_run_flagged(tmp_path):
    mod = _load()
    db = _db(tmp_path)
    c = sqlite3.connect(db)
    c.execute(
        "INSERT INTO executions (id,job_id,source,process_id,pid,status,claimed_at,started_at)"
        " VALUES ('e3','job3','builtin','p',999999,'running',?,?)",
        (_iso(datetime.now(timezone.utc)), _iso(datetime.now(timezone.utc))),
    )
    c.commit()
    c.close()
    findings = mod.evaluate(db, max_claim_age_s=300)
    assert any(f["key"] == "dead_run" for f in findings), findings
