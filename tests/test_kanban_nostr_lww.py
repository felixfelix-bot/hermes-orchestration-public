#!/usr/bin/env python3
"""LWW + first-completion-wins resolution for the Nostr kanban apply path.

Covers `state/manager/scripts/kanban-nostr-replicate.py` (kind 38010 inbound),
the fleet replication path that writes incoming remote kanban changes into the
local `kanban.db`.

Acceptance criteria under test:
  1. Concurrent identical-field edits converge to the higher-timestamp value
     on both machines.
  2. Simultaneous completions converge to the SAME first-completion result on
     both machines.
  3. No change is applied without a timestamp comparison (missing envelope
     timestamp => fail-closed discard).
  4. A structured conflict record is produced for every discarded/overridden
     change, through the conflict-logging hook.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "state" / "manager" / "scripts" / "kanban-nostr-replicate.py"


def _load():
    spec = importlib.util.spec_from_file_location("kanban_nostr_replicate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


k = _load()

# The real board schema carries every TASK_SYNC_COLUMNS entry; the fixture must
# too, otherwise the upsert path silently drops columns.
SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT,
    assignee TEXT,
    status TEXT NOT NULL,
    priority INTEGER DEFAULT 0,
    created_by TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    workspace_kind TEXT NOT NULL DEFAULT 'scratch',
    workspace_path TEXT,
    branch_name TEXT,
    tenant TEXT,
    result TEXT,
    idempotency_key TEXT,
    max_runtime_seconds INTEGER,
    skills TEXT,
    model_override TEXT,
    max_retries INTEGER,
    goal_mode INTEGER,
    goal_max_turns INTEGER,
    session_id TEXT
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY,
    task_id TEXT, author TEXT, body TEXT, created_at INTEGER
);
CREATE TABLE task_links (parent_id TEXT, child_id TEXT);
"""


@pytest.fixture()
def board(tmp_path, monkeypatch):
    """A real sqlite board DB plus an isolated state dir."""
    monkeypatch.setattr(k, "STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()
    db = tmp_path / "b" / "kanban.db"
    db.parent.mkdir()
    conn = sqlite3.connect(str(db))
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    return db


def row(**over):
    base = {
        "id": "t_abc", "title": "T", "body": "B", "assignee": None,
        "status": "running", "priority": 0, "created_by": "worker",
        "created_at": 1000, "started_at": 1100, "completed_at": None,
        "workspace_kind": "scratch", "workspace_path": None,
        "branch_name": None, "tenant": None, "result": None,
        "idempotency_key": None, "max_runtime_seconds": None,
        "skills": None, "model_override": None, "max_retries": None,
        "goal_mode": None, "goal_max_turns": None, "session_id": None,
    }
    base.update(over)
    return base


def seed(db, **over):
    r = row(**over)
    cols = list(r)
    conn = sqlite3.connect(str(db))
    conn.execute(
        f"INSERT INTO tasks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [r[c] for c in cols],
    )
    conn.commit()
    conn.close()
    return r


def get(db, field, task_id="t_abc"):
    conn = sqlite3.connect(str(db))
    v = conn.execute(f"SELECT {field} FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
    conn.close()
    return v


def conflicts(tmp_path):
    p = tmp_path / "state" / "kanban-nostr-conflicts.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# ── 1. LWW: higher timestamp wins, on both machines ─────────────────────────


def test_newer_remote_edit_is_applied(board, tmp_path):
    seed(board, title="old")
    applied = k.apply_task_snapshot(
        "b", row(title="new"), str(board),
        remote_ts=2000, remote_machine="alpha",
    )
    assert applied is True
    assert get(board, "title") == "new"
    recs = conflicts(tmp_path)
    assert recs, "an overriding change must produce a conflict record"
    assert recs[-1]["winner"] == "remote"
    assert recs[-1]["task_id"] == "t_abc"


def test_older_remote_edit_is_discarded(board, tmp_path):
    seed(board, title="local-newer")
    # local field timestamp is recorded by a previous applied change
    k.apply_task_snapshot("b", row(title="v1"), str(board), remote_ts=5000,
                          remote_machine="beta")
    applied = k.apply_task_snapshot("b", row(title="v0"), str(board),
                                    remote_ts=4000, remote_machine="alpha")
    assert applied is False
    assert get(board, "title") == "v1", "stale remote must not win"
    winners = {(r["type"], r["winner"]) for r in conflicts(tmp_path)}
    assert ("local_newer", "local") in winners


def test_equal_timestamps_use_lexicographic_machine_tiebreak(board, tmp_path):
    """Convergence: whatever machine we are, both sides pick the same winner."""
    # Machine 'alpha' holds title=A written at 7000; incoming from 'zeta' at 7000.
    seed(board, title="A")
    k.stamp_local_clock("b", "t_abc", ["title"], 7000, machine="alpha")
    k.apply_task_snapshot("b", row(title="Z"), str(board), remote_ts=7000,
                          remote_machine="zeta")
    winner_value = get(board, "title")
    recs = [r for r in conflicts(tmp_path) if r["type"] == "tiebreak"]
    assert recs, "a tie must be recorded as a tiebreak conflict"
    # Deterministic: the lexicographically GREATER machine wins.
    assert winner_value == ("Z" if "zeta" > "alpha" else "A")
    assert recs[-1]["winner"] == ("remote" if winner_value == "Z" else "local")


# ── 2. First completion wins (and both machines converge) ───────────────────


def test_first_completion_wins_over_a_later_completion(board, tmp_path):
    # Local completed first at 8000 by 'alpha'.
    seed(board, status="done", completed_at=8000)
    k.apply_task_snapshot("b", row(status="done", completed_at=8000), str(board),
                          remote_ts=8000, remote_machine="alpha")
    applied = k.apply_task_snapshot(
        "b", row(status="done", completed_at=9000), str(board),
        remote_ts=9000, remote_machine="beta",
    )
    assert applied is False, "a later completion must not overwrite the first"
    assert get(board, "completed_at") == 8000
    rec = [r for r in conflicts(tmp_path) if r["type"] == "completion_first_wins"][-1]
    assert rec["winner"] == "local"
    assert rec["local_ts"] == 8000 and rec["remote_ts"] == 9000
    assert rec["local_machine"] == "alpha" and rec["remote_machine"] == "beta"


def test_simultaneous_completions_converge_to_the_same_result(tmp_path, monkeypatch):
    """Two machines complete concurrently; each applies the other's event.

    Both must end with the SAME completion (earliest (ts, machine) pair), not
    'each keeps its own' — keeping local on both sides would never converge.
    """
    monkeypatch.setattr(k, "STATE_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir()

    def make_board(name):
        db = tmp_path / name / "kanban.db"
        db.parent.mkdir()
        conn = sqlite3.connect(str(db))
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()
        return db

    a_db, b_db = make_board("alpha"), make_board("beta")
    seed(a_db, id="t_race", status="done", completed_at=9001, title="T")
    seed(b_db, id="t_race", status="done", completed_at=9007, title="T")

    # alpha (completed 9001) receives beta's later completion; beta receives
    # alpha's earlier one (delivered late, out of order).
    k.apply_task_snapshot("b", row(id="t_race", status="done", completed_at=9007),
                          str(a_db), remote_ts=9007, remote_machine="beta")
    k.apply_task_snapshot("b", row(id="t_race", status="done", completed_at=9001),
                          str(b_db), remote_ts=9001, remote_machine="alpha")

    a = (get(a_db, "completed_at", "t_race"), get(a_db, "status", "t_race"))
    b = (get(b_db, "completed_at", "t_race"), get(b_db, "status", "t_race"))
    assert a == b, f"completions diverged: alpha={a} beta={b}"
    assert a[0] == 9001, "the earliest completion must win on both machines"
    assert a[1] == "done"


def test_completion_tie_on_timestamp_breaks_by_machine(tmp_path):
    """Identical completion timestamps must still converge deterministically."""
    monkeypatch_dir = tmp_path / "state"
    monkeypatch_dir.mkdir()
    k.STATE_DIR = str(monkeypatch_dir)
    try:
        def make_board(name):
            db = tmp_path / name / "kanban.db"
            db.parent.mkdir()
            conn = sqlite3.connect(str(db))
            conn.executescript(SCHEMA)
            conn.commit()
            conn.close()
            return db

        a_db, b_db = make_board("a2"), make_board("b2")
        seed(a_db, id="t_same", status="done", completed_at=9500, title="T")
        seed(b_db, id="t_same", status="done", completed_at=9500, title="T")

        k.apply_task_snapshot("b", row(id="t_same", status="done", completed_at=9500),
                              str(a_db), remote_ts=9500, remote_machine="beta")
        k.apply_task_snapshot("b", row(id="t_same", status="done", completed_at=9500),
                              str(b_db), remote_ts=9500, remote_machine="alpha")
        assert get(a_db, "completed_at", "t_same") == get(b_db, "completed_at", "t_same")
        assert get(a_db, "status", "t_same") == get(b_db, "status", "t_same")
    finally:
        k.STATE_DIR = str(REPO / "state")


# ── 3. No apply without a timestamp comparison ──────────────────────────────


def test_change_without_envelope_timestamp_is_discarded(board, tmp_path):
    seed(board, title="keep")
    applied = k.apply_task_snapshot("b", row(title="hijack"), str(board),
                                    remote_ts=None, remote_machine="alpha")
    assert applied is False
    assert get(board, "title") == "keep"
    rec = [r for r in conflicts(tmp_path) if r["type"] == "missing_timestamp"]
    assert rec and rec[-1]["winner"] == "local"


def test_change_without_source_machine_still_resolves(board, tmp_path):
    """Absent source_machine must not crash; the tiebreak degrades to local."""
    seed(board, title="keep")
    applied = k.apply_task_snapshot("b", row(title="newer"), str(board),
                                    remote_ts=99999, remote_machine=None)
    assert applied is True
    assert get(board, "title") == "newer"


def test_identical_snapshot_is_a_noop_without_conflict(board, tmp_path):
    seed(board, title="same", body="same")
    applied = k.apply_task_snapshot(
        "b", row(title="same", body="same"), str(board),
        remote_ts=123456, remote_machine="alpha",
    )
    assert applied is False
    assert conflicts(tmp_path) == [], "an unchanged snapshot is not a conflict"


# ── 4. Field-level convergence (independent fields don't clobber) ───────────


def test_independent_field_edits_both_survive(tmp_path):
    """Concurrent edits to DIFFERENT fields must both be kept on both sides."""
    (tmp_path / "state").mkdir()
    k.STATE_DIR = str(tmp_path / "state")
    try:
        def make_board(name):
            db = tmp_path / name / "kanban.db"
            db.parent.mkdir()
            conn = sqlite3.connect(str(db))
            conn.executescript(SCHEMA)
            conn.commit()
            conn.close()
            return db

        a_db, b_db = make_board("a3"), make_board("b3")
        seed(a_db, id="t_f", title="from-alpha", body="orig")
        seed(b_db, id="t_f", title="orig", body="from-beta")

        # Each side's own edit is its current value: alpha wrote title at t=300,
        # beta wrote body at t=200. Two DIFFERENT boards => no shared state.
        k.stamp_local_clock("alpha", "t_f", ["title"], 300, machine="alpha")
        k.stamp_local_clock("beta", "t_f", ["body"], 200, machine="beta")

        # Each side receives the other's snapshot. Neither field is clobbered,
        # because neither snapshot changes the other's field.
        assert k.apply_task_snapshot(
            "alpha", row(id="t_f", title="from-alpha", body="from-beta"),
            str(a_db), remote_ts=200, remote_machine="beta") is True
        assert k.apply_task_snapshot(
            "beta", row(id="t_f", title="from-alpha", body="from-beta"),
            str(b_db), remote_ts=300, remote_machine="alpha") is True

        for db in (a_db, b_db):
            assert get(db, "title", "t_f") == "from-alpha"
            assert get(db, "body", "t_f") == "from-beta"
    finally:
        k.STATE_DIR = str(REPO / "state")


def test_per_field_versions_stop_an_unrelated_edit_from_clobbering(tmp_path):
    """A newer whole-snapshot ts must NOT win a field it did not change.

    This is the regression the old task-wide `max(created_at,...)` comparison
    produced: alpha edits `title` at t=900; beta's snapshot at t=500 carries an
    older `body` it never touched. The `fts` envelope says body is still t=200,
    so beta's edit survives alpha's newer snapshot.
    """
    (tmp_path / "state").mkdir()
    k.STATE_DIR = str(tmp_path / "state")
    try:
        db = tmp_path / "c" / "kanban.db"
        db.parent.mkdir()
        conn = sqlite3.connect(str(db))
        conn.executescript(SCHEMA)
        conn.commit()
        conn.close()
        seed(db, id="t_g", title="alpha-title", body="beta-body")
        k.stamp_local_clock("c", "t_g", ["title"], 900, machine="alpha")
        k.stamp_local_clock("c", "t_g", ["body"], 800, machine="beta")

        # A newer whole-snapshot (ts=1000) that only ever changed `assignee`.
        # Its `fts` envelope reports the version of the value it CARRIES for
        # every other field: body is the stale one it last saw (t=500), while
        # our local body is t=800. So body must stay local; only assignee wins.
        applied = k.apply_task_snapshot(
            "c", row(id="t_g", title="alpha-title", body="stale-body",
                     assignee="worker-9"),
            str(db), remote_ts=1000, remote_machine="gamma",
            remote_field_ts={"assignee": 1000, "body": 500},
        )
        assert applied is True
        assert get(db, "assignee", "t_g") == "worker-9"
        assert get(db, "title", "t_g") == "alpha-title"
        assert get(db, "body", "t_g") == "beta-body", \
            "an untouched field was clobbered by an unrelated newer snapshot"
        body_conf = [r for r in conflicts(tmp_path)
                     if r["field"] == "body" and r["winner"] == "local"]
        assert body_conf, "the discarded body change must be logged"
        assert body_conf[-1]["type"] == "local_newer"

        # Control: the SAME snapshot with no fts envelope falls back to the
        # whole-snapshot ts and DOES win body — old-peer behaviour, unchanged.
        applied = k.apply_task_snapshot(
            "c", row(id="t_g", title="alpha-title", body="stale-body",
                     assignee="worker-9"),
            str(db), remote_ts=1001, remote_machine="gamma",
        )
        assert applied is True
        assert get(db, "body", "t_g") == "stale-body"
    finally:
        k.STATE_DIR = str(REPO / "state")


# ── 5. The conflict hook is the single funnel ───────────────────────────────


def test_conflict_record_shape(board, tmp_path):
    seed(board, title="old")
    k.apply_task_snapshot("b", row(title="new"), str(board), remote_ts=2000,
                          remote_machine="alpha")
    rec = conflicts(tmp_path)[-1]
    for key in ("type", "task_id", "local_ts", "remote_ts", "local_machine",
                "remote_machine", "winner"):
        assert key in rec, f"conflict record missing {key}: {rec}"
    assert rec["local_machine"] == k.hostname()


def test_envelope_normaliser_accepts_both_naming_schemes():
    """The metadata-envelope task may use source_machine/timestamp keys."""
    a = k.extract_envelope({"source_machine": "alpha", "timestamp": 42})
    assert a == (42, "alpha")
    b = k.extract_envelope({"tags": [["src", "beta"], ["ts", "43"]]})
    assert b == (43, "beta")
    c = k.extract_envelope({})
    assert c == (None, None)


# ── 6. Conflicts are auditable in anomaly_events (rule 3) ───────────────────


def anomalies(tmp_path):
    """Read the anomaly_events mirror written alongside the JSONL."""
    db = tmp_path / "anomaly.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT ts, severity, category, title, detail FROM anomaly_events"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    return rows


@pytest.fixture()
def anomaly_db(tmp_path, monkeypatch):
    """Point the anomaly mirror at a throwaway DB (never the live one)."""
    db = tmp_path / "anomaly.db"
    monkeypatch.setattr(k, "ANOMALY_DB_ENV", "KANBAN_NOSTR_ANOMALY_DB")
    monkeypatch.setenv("KANBAN_NOSTR_ANOMALY_DB", str(db))
    return db


def test_conflict_is_mirrored_into_anomaly_events(board, tmp_path, anomaly_db):
    seed(board, title="old")
    k.apply_task_snapshot("b", row(title="new"), str(board), remote_ts=2000,
                          remote_machine="alpha")
    rows = anomalies(tmp_path)
    assert rows, "a discarded/overridden change must be auditable in anomaly_events"
    ts, severity, category, title, detail = rows[-1]
    assert category == "kanban_conflict", f"unexpected category: {category}"
    assert severity in ("info", "warning")
    assert "t_abc" in (title or "") + (detail or "")
    payload = json.loads(detail)
    assert payload["board"] == "b" and payload["task_id"] == "t_abc"
    assert payload["winner"] in ("local", "remote")


def test_anomaly_mirror_is_off_by_default(board, tmp_path, monkeypatch):
    """With no DB configured the JSONL remains the only sink (no live-DB write)."""
    monkeypatch.delenv("KANBAN_NOSTR_ANOMALY_DB", raising=False)
    monkeypatch.setattr(k, "DEFAULT_ANOMALY_DB", "")
    seed(board, title="old")
    k.apply_task_snapshot("b", row(title="new"), str(board), remote_ts=2000,
                          remote_machine="alpha")
    assert conflicts(tmp_path), "the JSONL sink must still be written"
    assert not (tmp_path / "anomaly.db").exists()


def test_noop_snapshot_writes_no_anomaly(board, tmp_path, anomaly_db):
    seed(board, title="same")
    k.apply_task_snapshot("b", row(title="same"), str(board), remote_ts=1000,
                          remote_machine="alpha")
    assert anomalies(tmp_path) == [], "an unchanged snapshot is not a conflict"


def test_completion_first_wins_is_logged_as_anomaly(board, tmp_path, anomaly_db):
    seed(board, status="done", completed_at=8000)
    k.apply_task_snapshot(
        "b", row(status="done", completed_at=9000), str(board),
        remote_ts=9000, remote_machine="beta",
    )
    rows = anomalies(tmp_path)
    assert rows, "first-completion-wins must be auditable"
    payload = json.loads(rows[-1][4])
    assert payload["type"] == "completion_first_wins"
    assert payload["winner"] == "local"

