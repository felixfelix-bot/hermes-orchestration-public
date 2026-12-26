"""Adopting a whole backlog must not enrol it all for the same tick.

`adopt` stamped `recheck_at = now + 300` for every card, and the price tier is
`cheap` on this fleet, so all 13 parked cards would have become eligible in the
same 10-minute tick and landed on a 4-core node at once. A guard against
unaccountable dispatch must not itself dispatch a stampede.

`--stagger` spreads enrolment across the window instead: card *i* of *n* is
eligible at `now + step*i`, with `step` small enough that the whole backlog is
adopted inside the window the operator asked for, and large enough that no two
cards share a tick.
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


class Stagger(unittest.TestCase):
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
        for i in range(5):
            conn.execute("INSERT INTO tasks (id,title,status,urgency,assignee,body) VALUES"
                         f" ('t_{i}','card {i}','scheduled','defer','w','body {i}')")
        conn.commit()
        conn.close()

        self.ug = _load(GATE, f"gate_stagger_{id(self)}")
        self.ug.BOARDS = str(self.root / "boards")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.LOG = str(self.root / "log")
        self.ug.ALERT_STATE = str(self.root / "dedupe.json")
        self.ug.alert = lambda msg: None
        self.ug.log = lambda msg, stream=None: None
        self.dc = _load(REPO / "scripts/fleet/deferred_continuation.py", "dc_stagger")
        self.ug.deferred_continuation = self.dc
        self.ug.continuation_registry = lambda: self.dc.Registry(
            self.home / "state/c.db", "default", FakeRuntime())

    def rechecks(self):
        reg = self.ug.continuation_registry()
        rows = [reg.get(f"b/t_{i}") for i in range(5)]
        return sorted(r["recheck_at"] for r in rows)

    def test_stagger_separates_every_card(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--stagger", "600"]), 0)
        r = self.rechecks()
        self.assertEqual(len(r), 5)
        gaps = [b - a for a, b in zip(r, r[1:])]
        self.assertTrue(all(g >= 600 for g in gaps), f"cards share a window: {gaps}")

    def test_stagger_is_no_later_than_the_base_offset_by_count(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--stagger", "600"]), 0)
        reg = self.ug.continuation_registry()
        first = reg.get("b/t_0")["recheck_at"]
        last = reg.get("b/t_4")["recheck_at"]
        self.assertAlmostEqual(last - first, 4 * 600, delta=2)
        for i in range(5):
            self.assertLessEqual(reg.get(f"b/t_{i}")["recheck_at"], last)

    def test_stagger_is_idempotent(self):
        for _ in range(2):
            self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--stagger", "600"]), 0)
        self.assertEqual(len(set(self.rechecks())), 5)

    def test_without_stagger_behaviour_is_unchanged(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1"]), 0)
        r = self.rechecks()
        self.assertEqual(len(set(r)), 1, "the un-staggered path keeps one offset")

    def test_bad_stagger_is_refused(self):
        for bad in ("0", "-5", "abc", "999999"):
            with self.subTest(bad=bad):
                self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--stagger", bad]), 2)

    def test_stagger_and_dry_run_do_not_write(self):
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--stagger", "600",
                                            "--dry-run"]), 0)
        reg = self.ug.continuation_registry()
        self.assertIsNone(reg.get("b/t_0"))


if __name__ == "__main__":
    unittest.main()
