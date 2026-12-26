"""A fresh board must be usable, not silently un-settable.

Reported 2026-12-11: on a newly-created board `hermes-urgency set` failed with
`db write failed` and no explanation. `migrate()` adds the urgency columns
correctly, and four call sites (`gate_create`, `tick`, `gate_promote`,
`park-and-hold`) invoke it — but `cmd_set` never did. So on a board that had
never been touched by a create/promote/tick, the UPDATE hit

    sqlite3.OperationalError: no such column: urgency

which `sql()` swallows under its fail-open policy, surfacing only as
`db write failed`. That is the worst shape for this specific failure: the
operator cannot tell a missing column from a locked DB, and the card keeps its
old urgency (or none).

`register`, `cancel` and `adopt` read/write urgency too and must be usable on a
fresh board as well.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "scripts" / "fleet" / "urgency_gate.py"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeRuntime:
    def evidence(self, job_id):
        return {"profile": "default", "job_id": job_id, "enabled": True,
                "state": "scheduled", "next_run": 10 ** 12, "live": True,
                "home_covered": True, "served_profiles": [],
                "heartbeat_age": 1, "success_age": 1}


class FreshBoard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        (self.home / "cron").mkdir(parents=True)
        (self.home / "scripts").mkdir()
        (self.home / "state").mkdir()
        (self.home / "scripts" / "tick.sh").write_text("python3 urgency_gate.py tick\n")
        (self.home / "cron/jobs.json").write_text(json.dumps({"jobs": [
            {"id": "j1", "enabled": True, "state": "scheduled",
             "next_run_at": "2099-01-01T00:00:00+00:00", "script": "tick.sh"}]}))
        (self.root / "boards" / "fresh").mkdir(parents=True)
        self.db = self.root / "boards" / "fresh" / "kanban.db"
        # Exactly what a brand-new board looks like: no urgency columns.
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,"
                     " priority INTEGER DEFAULT 0, created_at INTEGER DEFAULT 0,"
                     " assignee TEXT, body TEXT)")
        conn.execute("INSERT INTO tasks (id,title,status) VALUES ('t_1','card','scheduled')")
        conn.commit()
        conn.close()

        self.ug = _load(GATE, f"gate_fresh_{id(self)}")
        self.ug.BOARDS = str(self.root / "boards")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.LOG = str(self.root / "log")
        self.ug.ALERT_STATE = str(self.root / "dedupe.json")
        self.ug.alert = lambda msg: None
        self.ug.log = lambda msg, stream=None: None
        self.dc = _load(REPO / "scripts/fleet/deferred_continuation.py", "dc_fresh")
        self.ug.deferred_continuation = self.dc
        self.ug.continuation_registry = lambda: self.dc.Registry(
            self.home / "state/c.db", "default", FakeRuntime())

    def columns(self):
        return {r[1] for r in sqlite3.connect(self.db).execute("PRAGMA table_info(tasks)")}

    def row(self):
        return sqlite3.connect(self.db).execute(
            "SELECT status, urgency, urgency_source FROM tasks WHERE id='t_1'").fetchone()

    def test_set_on_a_fresh_board_migrates_and_stamps(self):
        self.assertEqual(self.ug.cmd_set(["fresh", "t_1", "soon"]), 0)
        self.assertIn("urgency", self.columns())
        status, urgency, source = self.row()
        self.assertEqual(urgency, "soon")
        self.assertEqual(source, "operator")

    def test_set_never_reports_a_bare_write_failure(self):
        """The failure must name the cause, not 'db write failed'."""
        import io
        err = io.StringIO()
        real = self.ug.sys.stderr
        self.ug.sys.stderr = err
        try:
            self.assertEqual(self.ug.cmd_set(["fresh", "no_such_task", "soon"]), 2)
        finally:
            self.ug.sys.stderr = real
        msg = err.getvalue()
        self.assertIn("no_such_task", msg)
        self.assertNotEqual(msg.strip(), "db write failed")

    def test_register_works_on_a_fresh_board(self):
        meta = {"checkpoint": "cp", "scope": "s", "owner": "o", "urgency": "defer",
                "cost_policy": "cheap-only", "due_at": 10 ** 12, "recheck_at": 10 ** 11}
        self.assertEqual(self.ug.cmd_register(
            ["fresh", "t_1", "--job", "j1", "--metadata", json.dumps(meta)]), 0)
        self.assertEqual(self.ug.continuation_registry().get("fresh/t_1")["status"],
                         "pending")

    def test_cancel_works_on_a_fresh_board(self):
        meta = {"checkpoint": "cp", "scope": "s", "owner": "o", "urgency": "defer",
                "cost_policy": "cheap-only", "due_at": 10 ** 12, "recheck_at": 10 ** 11}
        self.ug.cmd_register(["fresh", "t_1", "--job", "j1", "--metadata", json.dumps(meta)])
        self.assertEqual(self.ug.cmd_cancel(["fresh", "t_1"]), 0)

    def test_migration_is_idempotent(self):
        """First pass adds the columns; every pass after is a no-op."""
        self.assertIs(self.ug.sql("fresh", self.ug.migrate), True)
        for _ in range(3):
            self.assertIs(self.ug.sql("fresh", self.ug.migrate), False)
        self.assertIn("urgency", self.columns())


if __name__ == "__main__":
    unittest.main()
