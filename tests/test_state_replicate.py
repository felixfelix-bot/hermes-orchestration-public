#!/usr/bin/env python3
"""Tests for Kalman history snapshot/replication (WS2A)."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "state_replicate", ROOT / "scripts" / "fleet" / "state_replicate.py")
sr = importlib.util.module_from_spec(SPEC)
sys.modules["state_replicate"] = sr
SPEC.loader.exec_module(sr)


def _db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE api_calls (ts REAL, total_tokens INTEGER)")
    con.execute("CREATE TABLE kalman_samples (ts REAL, will_exhaust INTEGER)")
    con.executemany("INSERT INTO api_calls VALUES (?,?)",
                    [(1000.0, 10), (2000.0, 20)])
    con.execute("INSERT INTO kalman_samples VALUES (2000.0, 0)")
    con.commit()
    con.close()
    return path


def test_snapshot_manifest_and_check(tmp_path):
    db = _db(tmp_path / "zai_usage.db")
    state = tmp_path / "kalman_state.json"
    state.write_text('{"providers": {"lane": {}}}')
    out = tmp_path / "snapshots"
    m = sr.snapshot(db=db, state=state, tuning=tmp_path / "missing.json",
                    out_dir=out, retain=3, epoch=4)
    assert m["ok"] is True
    assert m["db"]["api_calls_count"] == 2
    assert m["db"]["api_calls_max_ts"] == 2000.0
    assert "zai_usage.db" in m["files"]
    assert "kalman_state.json" in m["files"]
    assert m["leader_epoch"] == 4
    result = sr.check(db=db, out_dir=out, max_lag_s=120)
    assert result["ok"] is True


def test_check_fails_when_snapshot_is_stale(tmp_path):
    db = _db(tmp_path / "zai_usage.db")
    out = tmp_path / "snapshots"
    sr.snapshot(db=db, out_dir=out, state=tmp_path / "none.json",
                tuning=tmp_path / "none2.json", retain=3)
    con = sqlite3.connect(db)
    con.execute("INSERT INTO api_calls VALUES (?,?)", (999999.0, 5))
    con.commit()
    con.close()
    result = sr.check(db=db, out_dir=out, max_lag_s=0)
    assert result["ok"] is False
    assert "watermark lag" in result["reason"]


def test_dry_run_creates_nothing(tmp_path):
    db = _db(tmp_path / "zai_usage.db")
    out = tmp_path / "snapshots"
    m = sr.snapshot(db=db, out_dir=out, state=tmp_path / "none.json",
                    tuning=tmp_path / "none2.json", dry_run=True)
    assert m.get("dry_run") is True
    assert not out.exists()


def test_prune_keeps_newest(tmp_path):
    root = tmp_path / "snapshots"
    for name in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z"):
        (root / name).mkdir(parents=True)
    sr._prune(root, 2)
    assert [p.name for p in sorted(root.iterdir())] == [
        "20260102T000000Z", "20260103T000000Z"]


def test_latest_reads_manifest(tmp_path):
    root = tmp_path / "snapshots"
    d = root / "20260101T000000Z"
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"ts": 1, "ok": True}))
    got = sr.latest(root)
    assert got["ts"] == 1 and got["_dir"].endswith("20260101T000000Z")
