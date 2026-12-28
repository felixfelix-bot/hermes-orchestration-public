"""completion_watch: completed_at is not type-stable — do not filter it in SQL.

Measured fleet-wide 2026-10-15: the column mixes integer epochs, floats and
datetime STRINGS. SQLite type-orders TEXT above INTEGER, so `completed_at > ?`
silently EXCLUDES every string-dated row: those completions are never reported.
No crash, no warning — the quiet failure mode.
"""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "engine"))
import completion_watch as cw  # noqa: E402

SCHEMA = """create table tasks (id text primary key, title text, assignee text,
                               status text, completed_at, result text, body text);"""
NOW = 1783000000


def _board(tmp, name, rows):
    d = tmp / "boards" / name
    d.mkdir(parents=True)
    c = sqlite3.connect(d / "kanban.db")
    c.executescript(SCHEMA)
    for tid, value in rows:
        c.execute("insert into tasks values (?,?,?,?,?,?,?)",
                  (tid, tid, "w", "done", value, "ok", ""))
    c.commit(); c.close()
    return tmp / "boards"


def test_epoch_rows_are_reported(tmp_path, monkeypatch):
    boards = _board(tmp_path, "b", [("t_a", NOW - 60)])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    got = cw.query_completed(NOW - 3600)
    assert [r["id"] for r in got] == ["t_a"]


def test_string_dated_rows_are_not_spuriously_included(tmp_path, monkeypatch):
    """The regression, stated in the CORRECT direction.

    My first version of this test asserted that a string row was being DROPPED and
    used a since_ts far in the past. That test PASSED against the unfixed code — a
    vacuous test (caught in review). The real defect is the opposite: SQLite
    type-orders TEXT above INTEGER, so `completed_at > ?` SPURIOUSLY INCLUDES every
    string row no matter how old its represented time is.

    An OLD string row must therefore be EXCLUDED. The old SQL included it.
    """
    boards = _board(tmp_path, "b", [("t_ancient", "1970-01-01T00:00:00Z")])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    assert cw.query_completed(NOW - 3600) == [], (
        "a 1970 string row was reported as a recent completion — TEXT > INTEGER")


def test_recent_string_dated_rows_are_reported(tmp_path, monkeypatch):
    """The other half: a genuinely recent string row must still surface."""
    import datetime as _d
    recent = (_d.datetime.now(_d.timezone.utc) - _d.timedelta(minutes=5)).isoformat()
    boards = _board(tmp_path, "b", [("t_str", recent)])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    got = cw.query_completed(NOW - 3600)
    assert [r["id"] for r in got] == ["t_str"]


def test_old_rows_are_still_excluded(tmp_path, monkeypatch):
    """The filter must still work — we are broadening the parse, not the window."""
    boards = _board(tmp_path, "b", [("t_old", NOW - 10 * 86400)])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    assert cw.query_completed(NOW - 3600) == []


def test_unparseable_completed_at_is_skipped_not_fatal(tmp_path, monkeypatch):
    boards = _board(tmp_path, "b", [("t_ok", NOW - 60), ("t_junk", "not-a-date")])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    got = cw.query_completed(NOW - 3600)
    assert [r["id"] for r in got] == ["t_ok"]


def test_boolean_completed_at_is_not_a_1970_epoch(tmp_path, monkeypatch):
    """`bool` is an int subclass — True must not read as epoch second 1."""
    boards = _board(tmp_path, "b", [("t_bool", True), ("t_ok", NOW - 60)])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    got = cw.query_completed(NOW - 3600)
    assert [r["id"] for r in got] == ["t_ok"]


def test_non_finite_completed_at_is_skipped(tmp_path, monkeypatch):
    """'nan'/'inf' parse as floats but are not timestamps."""
    boards = _board(tmp_path, "b", [("t_nan", "nan"), ("t_ok", NOW - 60)])
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", boards)
    got = cw.query_completed(NOW - 3600)
    assert [r["id"] for r in got] == ["t_ok"]


def test_status_completed_is_treated_as_done(tmp_path, monkeypatch):
    """A card with status='completed' must not be invisible to the watcher.

    `status` is not canonical across the fleet: `hermes kanban --status` accepts
    only {archived,blocked,done,ready,review,running,scheduled,todo,triage}, yet
    6 rows fleet-wide carry 'completed' (measured 2026-10-15). A reader matching
    only 'done' silently never reports them — and the operator cannot even filter
    for them, because the CLI rejects the value.
    """
    boards = tmp_path / "boards" / "b"
    boards.mkdir(parents=True)
    c = sqlite3.connect(boards / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks values (?,?,?,?,?,?,?)",
              ("t_completed", "completed spelling", "w", "completed", NOW - 60, "ok", ""))
    c.commit(); c.close()
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", tmp_path / "boards")
    got = cw.query_completed(NOW - 3600)
    assert [r["id"] for r in got] == ["t_completed"], (
        "a status='completed' card was invisible to the watcher")


def test_canonical_done_still_works(tmp_path, monkeypatch):
    """Broadening must not break the normal path."""
    boards = tmp_path / "boards" / "b"
    boards.mkdir(parents=True)
    c = sqlite3.connect(boards / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks values (?,?,?,?,?,?,?)",
              ("t_done", "canonical", "w", "done", NOW - 60, "ok", ""))
    c.commit(); c.close()
    monkeypatch.setattr(cw, "KANBAN_BOARDS_DIR", tmp_path / "boards")
    assert [r["id"] for r in cw.query_completed(NOW - 3600)] == ["t_done"]
