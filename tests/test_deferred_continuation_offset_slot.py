"""One shared offset across boards, so a fleet-wide adoption never collides.

`--stagger` numbered cards *per board*, so adopting four boards each restarted
at offset 0 and four cards shared the first window. On a `cheap` tier that is
four workers in one tick against a `hermes_fleet_cap=3` node.

`--offset-slot <n>` lets the caller say "the first of my cards is slot n", so a
sequence of `adopt` calls can hand out globally unique windows:

    slot=0
    for b in art-jeff balloon infrastructure tollgate-module-basic-go; do
        adopt $b --job J --stagger 1200 --offset-slot $slot
        slot=$((slot + $(adopt $b --job J --dry-run | jq '.adopted|length')))
    done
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


class SharedOffset(unittest.TestCase):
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
        for board in ("a", "b"):
            (self.root / "boards" / board).mkdir(parents=True)
            conn = sqlite3.connect(self.root / "boards" / board / "kanban.db")
            conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,"
                         " urgency TEXT, urgency_deadline INTEGER, urgency_set_at INTEGER,"
                         " urgency_source TEXT, assignee TEXT, body TEXT)")
            for i in range(2):
                conn.execute("INSERT INTO tasks (id,title,status,urgency,assignee,body) "
                             f"VALUES ('t_{i}','c','scheduled','defer','w','body')")
            conn.commit()
            conn.close()

        self.ug = _load(GATE, f"gate_slot_{id(self)}")
        self.ug.BOARDS = str(self.root / "boards")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.LOG = str(self.root / "log")
        self.ug.ALERT_STATE = str(self.root / "dedupe.json")
        self.ug.alert = lambda msg: None
        self.ug.log = lambda msg, stream=None: None
        self.dc = _load(REPO / "scripts/fleet/deferred_continuation.py", "dc_slot")
        self.ug.deferred_continuation = self.dc
        self.ug.continuation_registry = lambda: self.dc.Registry(
            self.home / "state/c.db", "default", FakeRuntime())

    def rechecks(self):
        reg = self.ug.continuation_registry()
        out = []
        for board in ("a", "b"):
            for i in range(2):
                row = reg.get(f"{board}/t_{i}")
                if row:
                    out.append(row["recheck_at"])
        return sorted(out)

    def test_two_boards_at_slot_zero_collide(self):
        """Pins WHY --offset-slot exists: per-board numbering restarts at 0.

        Each call has its own `now`, so compare each board's window *offsets*
        rather than absolute epochs — a couple of seconds of wall clock between
        two invocations must not hide the collision being asserted.
        """
        for board in ("a", "b"):
            self.assertEqual(self.ug.cmd_adopt([board, "--job", "j1", "--stagger", "600"]), 0)
        reg = self.ug.continuation_registry()
        base = min(reg.get(f"{b}/t_{i}")["recheck_at"] for b in ("a", "b") for i in range(2))
        offsets = {round(reg.get(f"{b}/t_{i}")["recheck_at"] - base) for b in ("a", "b")
                   for i in range(2)}
        self.assertEqual(len(offsets), 2, f"two boards did not share windows: {offsets}")
        self.assertIn(0, offsets)

    def test_offset_slot_hands_out_globally_unique_windows(self):
        self.assertEqual(self.ug.cmd_adopt(["a", "--job", "j1", "--stagger", "600",
                                            "--offset-slot", "0"]), 0)
        self.assertEqual(self.ug.cmd_adopt(["b", "--job", "j1", "--stagger", "600",
                                            "--offset-slot", "2"]), 0)
        r = self.rechecks()
        self.assertEqual(len(set(r)), 4, f"windows collided: {r}")
        gaps = [b - a for a, b in zip(r, r[1:])]
        self.assertTrue(all(g >= 600 for g in gaps), gaps)

    def test_offset_slot_changes_only_the_starting_window(self):
        self.assertEqual(self.ug.cmd_adopt(["a", "--job", "j1", "--stagger", "600",
                                            "--offset-slot", "9"]), 0)
        reg = self.ug.continuation_registry()
        first = reg.get("a/t_0")["recheck_at"]
        second = reg.get("a/t_1")["recheck_at"]
        self.assertAlmostEqual(second - first, 600, delta=2)

    def test_offset_slot_requires_stagger(self):
        self.assertEqual(self.ug.cmd_adopt(["a", "--job", "j1", "--offset-slot", "3"]), 2)

    def test_bad_offset_slot_is_refused(self):
        for bad in ("-1", "abc", "10000"):
            with self.subTest(bad=bad):
                self.assertEqual(self.ug.cmd_adopt(["a", "--job", "j1", "--stagger",
                                                    "600", "--offset-slot", bad]), 2)

    def test_offset_slot_is_idempotent_and_dry_run_safe(self):
        self.assertEqual(self.ug.cmd_adopt(["a", "--job", "j1", "--stagger", "600",
                                            "--offset-slot", "4", "--dry-run"]), 0)
        self.assertIsNone(self.ug.continuation_registry().get("a/t_0"))
        for _ in range(2):
            self.assertEqual(self.ug.cmd_adopt(["a", "--job", "j1", "--stagger", "600",
                                                "--offset-slot", "4"]), 0)
        self.assertEqual(len(set(self.rechecks())), 2)


if __name__ == "__main__":
    unittest.main()
