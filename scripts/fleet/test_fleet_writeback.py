"""Regression test: a replayed fleet-done must not re-close a reopened card.

2026-09-17: a state purge reset the in-state `written_back` flag, so replayed
stale fleet-done events closed 6 cards that had been reopened to `ready`. The
durable ledger must make write-back fire at most once per (board, task).
"""
import sqlite3
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fleet_scheduler as fs  # noqa: E402


def _mkdb(root: Path, board: str, tid: str):
    d = root / "kanban" / "boards" / board
    d.mkdir(parents=True, exist_ok=True)
    db = d / "kanban.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT)")
    c.execute("CREATE TABLE task_comments (task_id TEXT, author TEXT, "
              "body TEXT, created_at INT)")
    c.execute("INSERT INTO tasks VALUES (?, 'ready')", (tid,))
    c.commit()
    c.close()
    return db


def _status(db: Path, tid: str) -> str:
    c = sqlite3.connect(db)
    st = c.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    c.close()
    return st


def test_writeback_ledger_prevents_replay(tmp_path):
    old_hermes, old_ledger = fs.HERMES, fs.WRITEBACK_LEDGER
    fs.HERMES = tmp_path
    fs.WRITEBACK_LEDGER = tmp_path / "fleet_writeback_ledger.json"
    try:
        db = _mkdb(tmp_path, "b", "t_1")
        state = {"advertised": {"b:t_1": {"board": "b", "task": "t_1"}}}
        fs._write_back_local("b:t_1", state, 0, True)
        assert _status(db, "t_1") == "done"
        # operator/guard reopens the card
        c = sqlite3.connect(db)
        c.execute("UPDATE tasks SET status='ready' WHERE id='t_1'")
        c.commit(); c.close()
        # replay the same stale fleet-done — ledger must make it a no-op
        fs._write_back_local("b:t_1", state, 0, True)
        assert _status(db, "t_1") == "ready", "replay re-closed a reopened card"
    finally:
        fs.HERMES, fs.WRITEBACK_LEDGER = old_hermes, old_ledger


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            with tempfile.TemporaryDirectory() as t:
                fn(Path(t))
            print("PASS", name)
