"""Tests for the coordinator DB snapshot + replication."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import coordinator_backup as cb  # noqa: E402


def _db(path: Path) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x INTEGER)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()
    con.close()
    return path


def test_snapshot_is_consistent_and_prunes(tmp_path):
    db = _db(tmp_path / "c.db")
    out = tmp_path / "backups"
    out.mkdir()
    for i in range(3):
        (out / f"fleet_coordinator-old{i}.db").write_bytes(b"")
    snap = cb.snapshot(db, out, keep=2)
    assert snap and snap.exists()
    assert len(list(out.glob("fleet_coordinator-*.db"))) <= 2
    con = sqlite3.connect(snap)
    assert con.execute("SELECT x FROM t").fetchone()[0] == 1
    con.close()


def test_replicate_pushes_each_host(tmp_path):
    snap = tmp_path / "s.db"
    snap.write_bytes(b"x")
    calls = []

    class P:
        returncode = 0
        stderr = ""

    def run(cmd, **kw):
        calls.append(cmd)
        return P()

    out = cb.replicate(snap, {"replicas": ["a", "b"],
                              "remote_path": "~/.hermes/x"}, run=run)
    assert [c[0] for c in calls] == ["scp", "scp"]
    assert [r["ok"] for r in out] == [True, True]


def test_run_once_no_remote(tmp_path):
    db = _db(tmp_path / "c.db")
    cfg = dict(cb.DEFAULTS, dir=str(tmp_path / "backups"), keep=2,
               replicas=[])
    rec = cb.run_once(cfg, remote=False, db=db)
    assert rec["snapshot"] and Path(rec["snapshot"]).exists()
    assert rec["replicas"] == []
