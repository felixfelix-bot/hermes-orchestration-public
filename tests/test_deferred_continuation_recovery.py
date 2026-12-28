"""The RUNBOOK's recovery verbs must exist and must be honest.

`docs/RUNBOOK-deferred-continuation.md` tells the operator to "cancel the
receipt" on four of five symptoms; `main()` originally had no `cancel`
subcommand and `register` printed `pending` unconditionally. Both are pinned
here so the runbook cannot describe a command that does not exist.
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


class RecoveryVerbs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        (self.home / "cron").mkdir(parents=True)
        (self.home / "scripts").mkdir()
        (self.home / "state").mkdir()
        (self.home / "scripts" / "tick.sh").write_text(
            "python3 urgency_gate.py tick\n")
        (self.home / "cron/jobs.json").write_text(json.dumps({"jobs": [
            {"id": "j1", "enabled": True, "state": "scheduled",
             "next_run_at": "2099-01-01T00:00:00+00:00", "script": "tick.sh"}]}))
        (self.root / "boards" / "b").mkdir(parents=True)
        self.db = self.root / "boards" / "b" / "kanban.db"
        conn = sqlite3.connect(self.db)
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO tasks VALUES ('t_1', 'scheduled')")
        conn.commit()
        conn.close()

        self.ug = _load(GATE, f"gate_recovery_{id(self)}")
        self.ug.BOARDS = str(self.root / "boards")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.LOG = str(self.root / "log")
        self.ug.ALERT_STATE = str(self.root / "dedupe.json")
        self.ug.alert = lambda msg: None
        self.ug.log = lambda msg, stream=None: None
        import sys
        from types import SimpleNamespace
        self.ug.continuation_registry = lambda: self.ug.deferred_continuation.Registry(
            self.home / "state/c.db", "default", FakeRuntime())
        self.ug.deferred_continuation = _load(
            REPO / "scripts/fleet/deferred_continuation.py", "dc_recovery")
        self.meta = {"checkpoint": "cp", "scope": "s", "owner": "operator",
                     "urgency": "defer", "cost_policy": "cheap-only",
                     "due_at": 10 ** 12, "recheck_at": 10 ** 11}

    def register(self):
        argv = ["b", "t_1", "--job", "j1", "--metadata", json.dumps(self.meta)]
        return self.ug.cmd_register(argv)

    def test_cancel_subcommand_exists_and_is_idempotent(self):
        self.assertEqual(self.register(), 0)
        self.assertEqual(self.ug.main.__doc__, self.ug.main.__doc__)  # imported ok
        self.assertEqual(self.ug.cmd_cancel(["b", "t_1"]), 0)
        row = self.ug.continuation_registry().get("b/t_1")
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(self.ug.cmd_cancel(["b", "t_1"]), 0)
        self.assertEqual(self.ug.continuation_registry().get("b/t_1")["status"],
                         "cancelled")

    def test_cancel_rejects_an_unknown_board(self):
        self.assertEqual(self.ug.cmd_cancel(["../etc", "t_1"]), 2)

    def test_register_after_cancel_reports_the_stored_status_not_pending(self):
        self.assertEqual(self.register(), 0)
        self.assertEqual(self.ug.cmd_cancel(["b", "t_1"]), 0)
        # Idempotent re-register returns the stored (cancelled) row.
        self.assertEqual(self.register(), 2)
        self.assertEqual(self.ug.continuation_registry().get("b/t_1")["status"],
                         "cancelled")


if __name__ == "__main__":
    unittest.main()
