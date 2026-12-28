#!/usr/bin/env python3
"""Tests for state-size-canary.py's snapshot-corpus + open-session checks.

The 2026-10-07 incident was caused by the snapshot CORPUS (9.56 GB) multiplied
from a manager state.db grown by never-ended sessions. The canary must watch
both the corpus and the open-session count, not just the live DB size.
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CANARY = ROOT / "state" / "manager" / "scripts" / "state-size-canary.py"


def _load():
    spec = importlib.util.spec_from_file_location("state_size_canary", CANARY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


canary = _load()


def test_snapshot_corpus_alert_boundary():
    assert canary.snapshot_corpus_alerts({"manager": 10}) == []
    big = canary.SNAPSHOT_CORPUS_LIMIT_BYTES + 1
    alerts = canary.snapshot_corpus_alerts({"manager": big})
    assert len(alerts) == 1 and "snapshot corpus" in alerts[0]


def test_open_session_alert_uses_per_profile_limits():
    assert canary.open_session_alerts({"manager": 10, "worker-base": 3}) == []
    assert canary.open_session_alerts(
        {"manager": canary.OPEN_SESSION_LIMIT_MANAGER + 1})
    assert canary.open_session_alerts(
        {"worker-base": canary.OPEN_SESSION_LIMIT_WORKER + 1})


def test_fleet_corpus_total_alert_boundary():
    assert canary.corpus_total_alerts(canary.SNAPSHOT_CORPUS_MAX_BYTES) == []
    assert canary.corpus_total_alerts(canary.SNAPSHOT_CORPUS_MAX_BYTES + 1)


def test_fleet_corpus_max_default_matches_disk_budget():
    import json
    budget = json.loads(
        (ROOT / "state" / "fleet" / "disk_budget.json").read_text())
    assert canary.SNAPSHOT_CORPUS_MAX_BYTES == budget["snapshot_corpus_max_bytes"], (
        "canary fleet-corpus default must equal disk_budget.json "
        "snapshot_corpus_max_bytes (single source)")


def test_snapshot_corpus_sizes_sums_only_snapshots(tmp_path):
    prof = tmp_path / "profiles" / "manager"
    prof.mkdir(parents=True)
    (prof / "state.db.snap-1").write_bytes(b"x" * 100)
    (prof / "state.db.snap-2").write_bytes(b"x" * 50)
    (prof / "state.db").write_bytes(b"x" * 10)  # the live DB is not the corpus
    sizes = canary.snapshot_corpus_sizes(tmp_path / "profiles")
    assert sizes["manager"] == 150


def test_open_session_counts(tmp_path):
    prof = tmp_path / "profiles" / "manager"
    prof.mkdir(parents=True)
    con = sqlite3.connect(str(prof / "state.db"))
    con.execute("CREATE TABLE sessions (id TEXT, ended_at REAL)")
    con.execute("INSERT INTO sessions VALUES ('a', NULL)")
    con.execute("INSERT INTO sessions VALUES ('b', 1.0)")
    con.commit()
    con.close()
    counts = canary.open_session_counts(tmp_path / "profiles")
    assert counts["manager"] == 1


def test_open_session_counts_tolerates_missing_table(tmp_path):
    prof = tmp_path / "profiles" / "manager"
    prof.mkdir(parents=True)
    con = sqlite3.connect(str(prof / "state.db"))
    con.execute("CREATE TABLE t (x)")
    con.commit()
    con.close()
    assert canary.open_session_counts(tmp_path / "profiles") == {}
