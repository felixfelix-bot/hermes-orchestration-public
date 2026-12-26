#!/usr/bin/env python3
"""Tests for scripts/fleet/burn_attribution_watchdog.py (card t_606e0084).

The regression under test — the misdiagnosis that opened the card:
`attribution.window_since` is the coverage START of a 48h lookback, so a
perfectly HEALTHY writer always has a newest window_since ~48h old. Reading that
as "last data time" made the writer look stalled by 2.2 days. Every healthy
fixture below therefore carries a 48h-old window_since; if that alone ever
trips a staleness finding, the card has regressed.
"""
from __future__ import annotations

import importlib.util
import json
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


baw = _load("burn_attribution_watchdog", "scripts/fleet/burn_attribution_watchdog.py")
bam = _load("burn_attribution_engine", "scripts/engine/burn_attribution.py")

NOW = 1_800_000_000.0
H = 3600.0
CRONTAB = ("20 */6 * * * nice -n 19 ionice -c3 /usr/bin/python3 "
           "/home/u/.hermes/bot/burn_attribution.py --since 48h "
           "#Ansible: burn-attribution-48h\n")


def _mkdb(path: Path, *, run_at=None, status=None, detail=None,
          attributed_at=None, window_since=None, with_health=True,
          with_attr=True) -> Path:
    """Build a realistic burn_attribution.db using the WRITER's own DDL."""
    con = sqlite3.connect(str(path))
    if with_attr:
        con.executescript(bam.ATTR_SCHEMA)
        if attributed_at is not None:
            rows = [("call-1", 1, "key", "glm-5.3", "default", "t_1", "worker",
                     "session", "sess-1", "inline", 1.0, 1000.0, 0.01)]
            con.executemany(
                "INSERT INTO attribution (attributed_at, window_since, call_id,"
                " ts, key_name, model, board, task_id, profile, kind, session_id,"
                " method, share, tokens_share, cost_share)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(attributed_at, window_since, r[0], attributed_at, r[2], r[3],
                  r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11], r[12])
                 for r in rows])
    if with_health:
        con.executescript(bam.HEALTH_SCHEMA)
        if run_at is not None:
            con.execute(
                "INSERT INTO writer_health (run_at, window_since, window_until,"
                " since_spec, rows_written, status, duration_s, host, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (run_at, window_since or (run_at - 48 * H), run_at, "48h", 10,
                 status or "ok", 12.0, "testhost", detail))
    con.commit()
    con.close()
    return path


def test_healthy_writer_is_ok_despite_48h_old_window_since(tmp_path):
    """THE regression test: by-design 48h lag must read as healthy.

    window_since is ~49h behind NOW here and the verdict is still OK — exactly
    the reading that the card's "stalled since 2026-10-06 18:20" got wrong.
    """
    db = _mkdb(tmp_path / "a.db", run_at=NOW - 1 * H, window_since=NOW - 49 * H,
               attributed_at=NOW - 1 * H)
    rep = baw.evaluate(db, crontab_text=CRONTAB, now=NOW)
    assert rep["stale"] is False, rep["findings"]
    assert rep["findings"] == []
    # the honest freshness anchors are the write stamps, not window_since
    assert rep["newest_window_since"] == NOW - 49 * H
    assert round(rep["run_age_s"] / H, 3) == 1.0


def test_missed_run_is_stale(tmp_path):
    """A genuinely missed cadence (the 2026-10-03 12h gap) must be visible."""
    db = _mkdb(tmp_path / "b.db", run_at=NOW - 20 * H,
               window_since=NOW - 68 * H, attributed_at=NOW - 20 * H)
    rep = baw.evaluate(db, crontab_text=CRONTAB, now=NOW)
    assert rep["stale"] is True
    assert [f["code"] for f in rep["findings"]] == ["writer_stale"]


def test_falls_back_to_attribution_when_health_table_absent(tmp_path):
    """A pre-writer_health DB (no writer_health table) still gets a verdict."""
    db = _mkdb(tmp_path / "c.db", with_health=False, attributed_at=NOW - 2 * H,
               window_since=NOW - 50 * H)
    rep = baw.evaluate(db, crontab_text=CRONTAB, now=NOW)
    assert rep["stale"] is False, rep["findings"]
    assert round(rep["run_age_s"] / H, 3) == 2.0
    db2 = _mkdb(tmp_path / "c2.db", with_health=False,
                attributed_at=NOW - 30 * H, window_since=NOW - 78 * H)
    assert baw.evaluate(db2, crontab_text=CRONTAB, now=NOW)["stale"] is True


def test_missing_db_is_stale(tmp_path):
    rep = baw.evaluate(tmp_path / "nope.db", crontab_text=CRONTAB, now=NOW)
    assert rep["stale"] is True
    assert "db_missing" in [f["code"] for f in rep["findings"]]


def test_missing_schedule_is_stale(tmp_path):
    """A silently removed writer schedule must be a finding, not a silence."""
    db = _mkdb(tmp_path / "d.db", run_at=NOW - 1 * H)
    rep = baw.evaluate(db, crontab_text="17 4 * * * /usr/bin/python3 other.py\n",
                       now=NOW)
    assert rep["stale"] is True
    assert "schedule_missing" in [f["code"] for f in rep["findings"]]


def test_writer_error_status_is_stale(tmp_path):
    db = _mkdb(tmp_path / "e.db", run_at=NOW - 1 * H, status="error",
               detail="sqlite3.OperationalError: disk I/O error")
    rep = baw.evaluate(db, crontab_text=CRONTAB, now=NOW)
    assert rep["stale"] is True
    codes = [f["code"] for f in rep["findings"]]
    assert "writer_error" in codes


def test_stale_after_boundary(tmp_path):
    """12h = exactly 2 x cadence: not stale. Just over: stale."""
    db = _mkdb(tmp_path / "f.db", run_at=NOW - 11.9 * H)
    assert baw.evaluate(db, crontab_text=CRONTAB, now=NOW)["stale"] is False
    db2 = _mkdb(tmp_path / "f2.db", run_at=NOW - 12.1 * H)
    assert baw.evaluate(db2, crontab_text=CRONTAB, now=NOW)["stale"] is True


def test_watchdog_queries_columns_the_writer_writes():
    """Contract: the watchdog's SELECTs must match the writer's DDL."""
    for col in ("run_at", "window_since", "window_until", "rows_written",
                "status", "detail"):
        assert col in bam.HEALTH_SCHEMA
    for col in ("attributed_at", "ts", "window_since"):
        assert col in bam.ATTR_SCHEMA


def test_main_exit_codes_and_json(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(baw, "read_crontab", lambda: CRONTAB)
    state = tmp_path / "state.json"
    # main() reads the real clock (no --now), so anchor on it here.
    t = time.time()
    ok = _mkdb(tmp_path / "g.db", run_at=t - 1 * H, window_since=t - 49 * H,
               attributed_at=t - 1 * H)
    rc = baw.main(["--db", str(ok), "--state", str(state), "--json", "--quiet"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stale"] is False
    assert json.loads(state.read_text())["stale"] is False

    stale = _mkdb(tmp_path / "h.db", run_at=t - 40 * H)
    rc = baw.main(["--db", str(stale), "--state", str(state), "--quiet"])
    assert rc == 3
    assert "STALE" in capsys.readouterr().out
    assert json.loads(state.read_text())["stale"] is True


def test_main_never_raises_on_a_corrupt_db(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(baw, "read_crontab", lambda: CRONTAB)
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a sqlite database at all" * 100)
    rc = baw.main(["--db", str(bad), "--state", str(tmp_path / "s.json"),
                   "--quiet"])
    assert rc == 3
    assert "db_unreadable" in capsys.readouterr().out
