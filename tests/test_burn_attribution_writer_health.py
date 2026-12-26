#!/usr/bin/env python3
"""Tests for the writer-side supervision added to burn_attribution.py
(card t_606e0084): writer_health rows, single-writer lock, retry, error capture.
"""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bam = _load("burn_attribution_engine", "scripts/engine/burn_attribution.py")


def _point_at(tmp_path, monkeypatch) -> Path:
    db = tmp_path / "burn.db"
    monkeypatch.setattr(bam, "ATTR_DB", db)
    monkeypatch.setattr(bam, "LOCK_PATH", tmp_path / ".burn.lock")
    monkeypatch.setattr(sys, "argv", ["burn_attribution.py"])
    return db


def _row(call_id="c1", ts=1.0):
    return {
        "call_id": call_id, "ts": ts, "key_name": "k", "model": "glm-5.3",
        "board": "default", "task_id": "t_1", "profile": "worker",
        "kind": "session", "session_id": "s1", "method": "inline",
        "share": 1.0, "tokens_share": 100.0, "cost_share": 0.01,
    }


def test_record_health_writes_a_row(tmp_path, monkeypatch):
    db = _point_at(tmp_path, monkeypatch)
    bam.record_health(run_at=1234.0, window_since=1.0, window_until=1234.0,
                      since_spec="48h", rows_written=7, status="ok",
                      duration_s=3.5)
    con = sqlite3.connect(str(db))
    row = con.execute("SELECT run_at, since_spec, rows_written, status,"
                      " duration_s, host FROM writer_health").fetchone()
    con.close()
    assert row[0] == 1234.0 and row[1] == "48h" and row[2] == 7
    assert row[3] == "ok" and row[4] == 3.5 and row[5]


def test_record_health_never_raises(tmp_path, monkeypatch, capsys):
    """Health recording must not be able to break a writer run."""
    monkeypatch.setattr(bam, "ATTR_DB", tmp_path / "nodir" / "x" / "burn.db")
    bam.record_health(run_at=1.0, window_since=0.0, window_until=1.0,
                      since_spec="48h", rows_written=None, status="error",
                      duration_s=0.1, detail="boom")
    assert "could not record writer_health" in capsys.readouterr().err


def test_write_rows_replaces_rather_than_duplicates(tmp_path, monkeypatch):
    db = _point_at(tmp_path, monkeypatch)
    assert bam.write_rows(100.0, [_row("c1"), _row("c2")]) == 2
    assert bam.write_rows(100.0, [_row("c3")]) == 1
    con = sqlite3.connect(str(db))
    ids = [r[0] for r in con.execute("SELECT call_id FROM attribution")]
    con.close()
    assert ids == ["c3"], ids


def test_write_rows_is_atomic_on_failure(tmp_path, monkeypatch):
    """A failing insert must not leave the previous snapshot deleted."""
    db = _point_at(tmp_path, monkeypatch)
    bam.write_rows(100.0, [_row("keep")])
    bad = _row("bad")
    del bad["cost_share"]                      # KeyError mid-many-insert
    try:
        bam.write_rows(100.0, [_row("x"), bad])
    except KeyError:
        pass
    con = sqlite3.connect(str(db))
    ids = [r[0] for r in con.execute("SELECT call_id FROM attribution")]
    con.close()
    assert ids == ["keep"], ids


def test_lock_is_exclusive_and_released(tmp_path, monkeypatch):
    _point_at(tmp_path, monkeypatch)
    fd = bam.acquire_lock()
    assert fd is not None
    assert bam.acquire_lock() is None           # second run must back off
    bam.release_lock(fd)
    assert not bam.LOCK_PATH.exists()
    fd2 = bam.acquire_lock()
    assert fd2 is not None
    bam.release_lock(fd2)


def test_stale_lock_is_broken(tmp_path, monkeypatch, capsys):
    _point_at(tmp_path, monkeypatch)
    bam.LOCK_PATH.write_text("pid=1 started=0\n")
    old = time.time() - bam.STALE_LOCK_S - 60
    import os
    os.utime(bam.LOCK_PATH, (old, old))
    fd = bam.acquire_lock()
    assert fd is not None, "a SIGKILLed run must not wedge the writer forever"
    bam.release_lock(fd)
    assert "breaking stale lock" in capsys.readouterr().err


def test_retry_recovers_from_disk_io_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(bam.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("disk I/O error")
        return "written"

    assert bam._retry(flaky, attempts=3) == "written"
    assert calls["n"] == 3
    assert "transient sqlite error" in capsys.readouterr().err


def test_retry_gives_up_and_does_not_mask_other_errors(tmp_path, monkeypatch,
                                                       capsys):
    monkeypatch.setattr(bam.time, "sleep", lambda *_: None)

    def always():
        raise sqlite3.OperationalError("disk I/O error")

    try:
        bam._retry(always, attempts=2)
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("must re-raise after exhausting attempts")

    def syntax_err():
        raise sqlite3.OperationalError("near \"nope\": syntax error")

    try:
        bam._retry(syntax_err, attempts=3)
    except sqlite3.OperationalError as e:
        assert "syntax error" in str(e)
    else:
        raise AssertionError("non-transient errors must not be retried")


def test_main_skips_when_lock_held(tmp_path, monkeypatch, capsys):
    """A concurrent run must make this tick a no-op, not a failure."""
    _point_at(tmp_path, monkeypatch)
    fd = bam.acquire_lock()
    monkeypatch.setattr(bam, "attribute_window",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("must not attribute while locked")))
    try:
        rc = bam.main()
    finally:
        bam.release_lock(fd)
    assert rc == 0
    assert "another run holds" in capsys.readouterr().out


def test_main_records_error_health_instead_of_vanishing(tmp_path, monkeypatch):
    """The 2026-10-03 gap: a run that dies must leave a durable trace."""
    db = _point_at(tmp_path, monkeypatch)
    monkeypatch.setattr(bam, "attribute_window",
                        lambda *a, **k: (_ for _ in ()).throw(
                            sqlite3.OperationalError("disk I/O error")))
    monkeypatch.setattr(bam, "_retry", lambda fn, **k: fn())
    rc = bam.main()
    assert rc == 1
    con = sqlite3.connect(str(db))
    row = con.execute("SELECT status, detail FROM writer_health"
                      " ORDER BY run_id DESC LIMIT 1").fetchone()
    con.close()
    assert row[0] == "error"
    assert "disk I/O error" in row[1]
    assert not bam.LOCK_PATH.exists(), "the lock must be released on failure"


def test_main_records_ok_health_on_success(tmp_path, monkeypatch, capsys):
    db = _point_at(tmp_path, monkeypatch)
    monkeypatch.setattr(bam, "attribute_window",
                        lambda *a, **k: ({"total_tokens": 0}, [_row("c9")]))
    monkeypatch.setattr(bam, "print_report", lambda *a, **k: None)
    rc = bam.main()
    assert rc == 0
    con = sqlite3.connect(str(db))
    row = con.execute("SELECT status, rows_written, since_spec FROM"
                      " writer_health ORDER BY run_id DESC LIMIT 1").fetchone()
    n = con.execute("SELECT COUNT(*) FROM attribution").fetchone()[0]
    con.close()
    assert row[0] == "ok" and row[1] == 1 and row[2] == "48h"
    assert n == 1


def test_main_retries_a_transient_read_failure(tmp_path, monkeypatch, capsys):
    """The one REAL production miss (run 2026-10-05 10:20 UTC) died in the READ
    path — `load_calls()` -> `sqlite3.OperationalError: disk I/O error`. The
    in-run retry must cover the read path, not only write_rows()."""
    db = _point_at(tmp_path, monkeypatch)
    monkeypatch.setattr(bam.time, "sleep", lambda *_: None)
    monkeypatch.setattr(bam, "print_report", lambda *a, **k: None)
    calls = {"n": 0}

    def flaky_read(since, min_tokens=0):
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("disk I/O error")
        return {"total_tokens": 0}, [_row("c7")]

    monkeypatch.setattr(bam, "attribute_window", flaky_read)
    assert bam.main() == 0, "a transient read failure must not fail the run"
    assert calls["n"] == 3, "the read path must be retried like the write path"
    con = sqlite3.connect(str(db))
    row = con.execute("SELECT status, rows_written FROM writer_health"
                      " ORDER BY run_id DESC LIMIT 1").fetchone()
    n = con.execute("SELECT COUNT(*) FROM attribution").fetchone()[0]
    con.close()
    assert row == ("ok", 1), row
    assert n == 1


def test_main_does_not_retry_a_non_transient_read_failure(tmp_path,
                                                          monkeypatch):
    """Only the transient class is retried; a real bug must still surface as an
    error health row on the first attempt."""
    db = _point_at(tmp_path, monkeypatch)
    monkeypatch.setattr(bam.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def broken_read(since, min_tokens=0):
        calls["n"] += 1
        raise sqlite3.OperationalError('near "nope": syntax error')

    monkeypatch.setattr(bam, "attribute_window", broken_read)
    assert bam.main() == 1
    assert calls["n"] == 1, "a non-transient error must not be retried"
    con = sqlite3.connect(str(db))
    row = con.execute("SELECT status, detail FROM writer_health"
                      " ORDER BY run_id DESC LIMIT 1").fetchone()
    con.close()
    assert row[0] == "error" and "syntax error" in row[1]
