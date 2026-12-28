"""`adopt` migrates pre-registry deferred cards without an unaudited release.

Holding a receiptless card indefinitely is stranding; releasing it on price is
an unleased, uncheckpointed dispatch of the whole parked backlog at once.
`adopt` is the deliberate middle: one command per board turns each parked card
into a real receipt built from the card's OWN body (that body *is* the
checkpoint), so the existing tick then continues it under the normal lease.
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


class Adopt(unittest.TestCase):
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
        (self.root / "boards" / "b").mkdir(parents=True)
        conn = sqlite3.connect(self.root / "boards" / "b" / "kanban.db")
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,"
                     " urgency TEXT, urgency_deadline INTEGER, urgency_set_at INTEGER,"
                     " urgency_source TEXT, assignee TEXT, body TEXT)")
        conn.execute("INSERT INTO tasks (id,title,status,urgency,assignee,body) VALUES"
                     " ('t_1','Review PR #891','scheduled','defer','worker-reviewer-glm',"
                     " 'Review PR #891 at 41ea83b8ed4e. Scope: that diff only.')")
        conn.execute("INSERT INTO tasks (id,title,status,urgency,assignee,body) VALUES"
                     " ('t_2','done thing','done','defer','x','body')")
        conn.execute("INSERT INTO tasks (id,title,status,urgency,assignee,body) VALUES"
                     " ('t_3','no body','scheduled','batch','x',NULL)")
        conn.commit()
        conn.close()

        self.ug = _load(GATE, f"gate_adopt_{id(self)}")
        self.ug.BOARDS = str(self.root / "boards")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.LOG = str(self.root / "log")
        self.ug.ALERT_STATE = str(self.root / "dedupe.json")
        self.ug.alert = lambda msg: None
        self.ug.log = lambda msg, stream=None: None
        self.dc = _load(REPO / "scripts/fleet/deferred_continuation.py", "dc_adopt")
        self.ug.deferred_continuation = self.dc
        self.ug.continuation_registry = lambda: self.dc.Registry(
            self.home / "state/c.db", "default", FakeRuntime())

    def test_adopt_uses_the_card_body_as_the_checkpoint(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1"]), 0)
        row = self.ug.continuation_registry().get("b/t_1")
        self.assertEqual(row["status"], "pending")
        self.assertIn("Review PR #891 at 41ea83b8ed4e", row["checkpoint"])
        self.assertEqual(row["owner"], "worker-reviewer-glm")
        self.assertEqual(row["cost_policy"], "cheap-only")

    def test_adopt_skips_terminal_and_bodyless_cards(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1"]), 0)
        reg = self.ug.continuation_registry()
        self.assertIsNone(reg.get("b/t_2"), "a done card must not gain a continuation")
        self.assertIsNone(reg.get("b/t_3"), "no body means no checkpoint; never invent one")

    def test_adopt_is_idempotent(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1"]), 0)
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1"]), 0)
        conn = sqlite3.connect(self.home / "state/c.db")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM continuations").fetchone()[0], 1)

    def test_adopt_never_writes_the_board(self):
        before = (self.root / "boards" / "b" / "kanban.db").read_bytes()
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1"]), 0)
        self.assertEqual(before, (self.root / "boards" / "b" / "kanban.db").read_bytes(),
                         "adopt must only add receipts; the tick releases")

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--dry-run"]), 0)
        self.assertIsNone(self.ug.continuation_registry().get("b/t_1"))

    def test_requires_an_armed_tick_job(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "nope"]), 2)
        self.assertEqual(self.ug.cmd_adopt(["b"]), 2)
