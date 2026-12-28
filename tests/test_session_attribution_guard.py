#!/usr/bin/env python3
"""Tests for scripts/fleet/session_attribution_guard.py.

The guard exists because api_calls.session_id was ~50% NULL (consult
2026-10-09) and the router now stamps a deterministic `auto:` best-effort
bucket when the client sends no header. The guard counts BOTH NULL and
synthetic as unattributed and must fail (exit 3) when that share exceeds the
threshold, so a partly-attributed fleet can never look green.

Run: python3 -m pytest tests/test_session_attribution_guard.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


g = _load("session_attribution_guard", "scripts/fleet/session_attribution_guard.py")

NOW = 1_800_000_000.0


def _mkdb(path: Path, rows) -> Path:
    """rows: iterable of (ts, session_id)."""
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE api_calls (id INTEGER PRIMARY KEY, ts REAL,"
                " session_id TEXT, total_tokens INTEGER DEFAULT 0)")
    con.executemany("INSERT INTO api_calls (ts, session_id) VALUES (?,?)",
                    list(rows))
    con.commit()
    con.close()
    return path


def test_above_threshold_fails(tmp_path):
    """THE deliverable: unattributed share over the threshold fails."""
    db = _mkdb(tmp_path / "a.db",
               [(NOW - 10, None)] * 6 + [(NOW - 10, "sess-1")] * 4)
    rep = g.evaluate(str(db), window_hours=1.0, threshold=0.10, now=NOW)
    assert rep["status"] == g.FAIL
    assert rep["unattributed_share"] == 0.6
    assert rep["total"] == 10


def test_below_threshold_ok(tmp_path):
    db = _mkdb(tmp_path / "b.db",
               [(NOW - 10, None)] * 1 + [(NOW - 10, "sess")] * 19)
    rep = g.evaluate(str(db), window_hours=1.0, threshold=0.10, now=NOW)
    assert rep["status"] == g.OK
    assert rep["unattributed_share"] == 0.05


def test_router_synthetic_bucket_counts_as_unattributed_not_true(tmp_path):
    """A stamped `auto:` row is best-effort, NOT true session attribution.

    This is the anti-vacuous-green test: after the router fix the NULL share can
    be 0 while half the fleet is still unattributed, and the guard must say so.
    """
    db = _mkdb(tmp_path / "c.db",
               [(NOW - 10, "auto:ua:OpenAI-Python-abc123456789")] * 5
               + [(NOW - 10, "sess-real")] * 5)
    rep = g.evaluate(str(db), window_hours=1.0, threshold=0.10, now=NOW)
    assert rep["null_share"] == 0.0
    assert rep["synthetic_share"] == 0.5
    assert rep["unattributed_share"] == 0.5
    assert rep["status"] == g.FAIL


def test_rows_outside_window_are_ignored(tmp_path):
    db = _mkdb(tmp_path / "d.db",
               [(NOW - 7200, None)] * 100 + [(NOW - 10, "sess")] * 10)
    rep = g.evaluate(str(db), window_hours=1.0, threshold=0.10, now=NOW)
    assert rep["total"] == 10
    assert rep["status"] == g.OK


def test_empty_window_is_void_not_green(tmp_path):
    db = _mkdb(tmp_path / "e.db", [])
    rep = g.evaluate(str(db), window_hours=1.0, threshold=0.10, now=NOW)
    assert rep["status"] == g.VOID
    rep2 = g.evaluate(str(db), window_hours=1.0, threshold=0.10, now=NOW,
                      allow_empty=True)
    assert rep2["status"] == g.OK


def test_missing_db_fails_closed():
    rep = g.evaluate("/nonexistent/nope.db", now=NOW)
    assert rep["status"] == g.FAIL
    assert rep["error"] == "db_missing"


def test_corrupt_db_fails_closed(tmp_path):
    p = tmp_path / "bad.db"
    p.write_bytes(b"not sqlite" * 100)
    rep = g.evaluate(str(p), now=NOW)
    assert rep["status"] == g.FAIL
    assert rep["error"].startswith("db_unreadable")


def test_main_exit_codes(tmp_path, capsys):
    ok = _mkdb(tmp_path / "ok.db", [(NOW - 10, "sess")] * 20)
    rc = g.main(["--db", str(ok), "--now", str(NOW), "--window-hours", "1",
                 "--threshold", "0.1", "--quiet", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"

    bad = _mkdb(tmp_path / "bad2.db", [(NOW - 10, None)] * 9
                + [(NOW - 10, "sess")])
    rc = g.main(["--db", str(bad), "--now", str(NOW), "--threshold", "0.1"])
    assert rc == 3
    assert "FAIL" in capsys.readouterr().out

    empty = _mkdb(tmp_path / "empty.db", [])
    rc = g.main(["--db", str(empty), "--now", str(NOW), "--quiet"])
    assert rc == 2


def test_null_share_zero_after_router_fix_is_genuine_ok_only_when_attributed(tmp_path):
    """Sanity: 100% real sessions -> unattributed 0 -> ok."""
    db = _mkdb(tmp_path / "f.db", [(NOW - 1, "sess-x")] * 50)
    rep = g.evaluate(str(db), now=NOW, threshold=0.10, window_hours=1.0)
    assert rep["status"] == g.OK
    assert rep["unattributed_share"] == 0.0
