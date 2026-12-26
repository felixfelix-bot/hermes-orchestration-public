"""Deferred continuation receipts: registration, lease release, audit (CG-11).

Every fixture lives under a temp HERMES_HOME; nothing here may touch the real
``~/.hermes/state``. A receipt is only accepted when the referenced cron job is
armed AND its script actually invokes ``urgency_gate.py tick``.
"""
import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
UG_PATH = HERE.parent / "scripts" / "fleet" / "urgency_gate.py"
DC_PATH = HERE.parent / "scripts" / "fleet" / "deferred_continuation.py"

TICK_SCRIPT = (
    "#!/bin/sh\n"
    'exec /usr/bin/python3 "$HOME/.hermes/scripts/urgency_gate.py" tick\n'
)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dc = _load(DC_PATH, "deferred_continuation_for_urgency")
u = _load(UG_PATH, "urgency_gate_integration")


class _Proc:
    def __init__(self, returncode=0):
        self.returncode = returncode
        self.stdout = ""
        self.stderr = ""


class _Runtime:
    """Evidence source: an armed job roster the test controls."""

    def __init__(self, clock):
        self.clock = clock
        self.jobs = {"j1": True}

    def evidence(self, job_id):
        if not self.jobs.get(job_id):
            raise ValueError("no such armed job")
        return {"profile": "default", "job_id": job_id, "enabled": True,
                "state": "scheduled", "next_run": self.clock() + 3600,
                "live": True, "served_profiles": ["default"],
                "heartbeat_age": 1, "success_age": 1}


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        (self.home / "cron").mkdir(parents=True)
        (self.home / "scripts").mkdir()
        (self.home / "state").mkdir()
        self.write_job("j1", "deferred-continuation-tick.sh", TICK_SCRIPT)

        (self.root / "boards" / "b").mkdir(parents=True)
        self.db = self.root / "boards" / "b" / "kanban.db"
        conn = sqlite3.connect(self.db)
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,"
            " urgency TEXT, urgency_deadline INTEGER, urgency_set_at INTEGER,"
            " urgency_source TEXT, priority INTEGER DEFAULT 0,"
            " created_at INTEGER DEFAULT 0)")
        conn.commit()
        conn.close()

        self.now = [time.time()]
        self.clock = lambda: self.now[0]
        self.runtime = _Runtime(self.clock)
        self.registry = dc.Registry(self.home / "state" / "deferred-continuations.db",
                                    "default", self.runtime, clock=self.clock)

        self.ug = u
        self.ug.BOARDS = str(self.root / "boards")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.TIER_CACHE = str(self.root / "tier.json")
        self.ug.AUTODISPATCH = str(self.root / "autodispatch.txt")
        self.ug.LOG = str(self.root / "urgency-gate.log")
        # Alert dedupe is a real file with a 6h window: point it at the fixture
        # or one test silences the next one's `legacy-orphan`.
        self.ug.ALERT_STATE = str(self.root / "alert-dedupe.json")
        self.ug.TRIAGE_TOUCH = str(self.root / "urgency-triage.touch")
        self.ug.touch_triage = lambda: None
        self.ug.log = lambda msg, stream=None: None
        self.ug.alert = lambda msg: None
        self.ug.continuation_registry = lambda: self.registry
        self.calls = []

        def fake_kb(board, *args, **kwargs):
            self.calls.append((board,) + args)
            return _Proc(self.kb_rc)
        self.kb_rc = 0
        self.ug.kb = fake_kb
        self._tier = "cheap"
        self.ug.price_tier = lambda: {"ts": 0, "tier": self._tier,
                                      "evidence": ["test"]}

    def write_job(self, job_id, script, body=None, enabled=True):
        path = self.home / "cron" / "jobs.json"
        payload = json.loads(path.read_text()) if path.exists() else {"jobs": []}
        payload["jobs"] = [j for j in payload["jobs"] if j["id"] != job_id]
        payload["jobs"].append({
            "id": job_id, "name": job_id, "script": script, "enabled": enabled,
            "state": "scheduled" if enabled else "paused",
            "next_run_at": "2099-01-01T00:00:00+00:00",
            "paused_at": None if enabled else "2026-01-01T00:00:00+00:00"})
        path.write_text(json.dumps(payload))
        if body is not None:
            (self.home / "scripts" / script).write_text(body)

    def add_task(self, tid, status, urgency=None):
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO tasks (id, title, status, urgency, priority,"
                     " created_at) VALUES (?, ?, ?, ?, 0, 0)",
                     (tid, tid, status, urgency))
        conn.commit()
        conn.close()

    def set_status(self, tid, status):
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        conn.commit()
        conn.close()

    def task_row(self, tid):
        conn = sqlite3.connect(self.db)
        row = conn.execute("SELECT status, urgency FROM tasks WHERE id=?",
                           (tid,)).fetchone()
        conn.close()
        return row

    def metadata(self, **overrides):
        base = {"checkpoint": "Reviewed A; next verify B on fresh head.",
                "scope": "Verify B only", "cost_policy": "cheap-only",
                "urgency": "defer", "owner": "operator",
                "due_at": self.now[0] + 86400, "recheck_at": self.now[0] + 60}
        base.update(overrides)
        return base

    def register(self, key="b/t_1", **overrides):
        return self.registry.register(key=key, authorized=True,
                                      job_id="j1", **self.metadata(**overrides))

    def verbs(self):
        return [c[1] for c in self.calls]

    def tier(self, value):
        self._tier = value


class TestCreateGate(_Base):
    def test_create_deferred_requires_registered_existing_task(self):
        self.ug.run_real = lambda args: self.fail("create must not call the CLI")
        self.assertEqual(self.ug.gate_create(["create", "work", "--urgency", "defer"]), 2)
        self.assertEqual(self.ug.gate_create(["create", "work", "--urgency", "batch"]), 2)


class TestCmdSetReceipt(_Base):
    def test_set_deferred_without_receipt_never_writes(self):
        """Refusal is an exit 2 with guidance, not a traceback.

        Automation (`kanban_remote.py create --urgency defer`, card scripts)
        calls this path; an uncaught exception reads as a crash and leaves the
        card's urgency ambiguous.
        """
        self.add_task("t_1", "scheduled")
        self.assertEqual(self.ug.cmd_set(["b", "t_1", "defer"]), 2)
        self.assertEqual(self.task_row("t_1"), ("scheduled", None))

    def test_set_deferred_with_receipt_stamps_but_never_releases_outside_lease(self):
        self.add_task("t_1", "scheduled")
        self.register()
        self.tier("cheap")
        self.assertEqual(self.ug.cmd_set(["b", "t_1", "defer"]), 0)
        self.assertEqual(self.task_row("t_1"), ("scheduled", "defer"))
        self.assertNotIn("unblock", self.verbs())


class TestRegisterCommand(_Base):
    def test_register_persists_json_checkpoint_and_receipt(self):
        self.add_task("t_1", "scheduled")
        meta = self.metadata(due_at="2099-01-01T00:00:00+00:00",
                             recheck_at=self.now[0] + 60)
        rc = self.ug.cmd_register(["b", "t_1", "--job", "j1",
                                   "--metadata", json.dumps(meta)])
        self.assertEqual(rc, 0)
        row = self.registry.get("b/t_1")
        self.assertEqual(row["checkpoint"], meta["checkpoint"])
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["job_id"], "j1")
        self.assertEqual(row["profile"], "default")

    def test_register_refuses_unknown_task_missing_checkpoint_and_bad_times(self):
        rc = self.ug.cmd_register(["b", "t_absent", "--job", "j1",
                                   "--metadata", json.dumps(self.metadata())])
        self.assertEqual(rc, 2)
        self.add_task("t_1", "scheduled")
        for meta in ({k: v for k, v in self.metadata().items() if k != "checkpoint"},
                     self.metadata(checkpoint="   "),
                     self.metadata(due_at=self.now[0] - 1, recheck_at=self.now[0] - 2),
                     self.metadata(cost_policy="paid")):
            with self.subTest(meta=meta):
                rc = self.ug.cmd_register(["b", "t_1", "--job", "j1",
                                           "--metadata", json.dumps(meta)])
                self.assertEqual(rc, 2)
        self.assertIsNone(self.registry.get("b/t_1"))

    def test_register_refuses_a_cron_job_that_does_not_invoke_the_tick(self):
        self.add_task("t_1", "scheduled")
        self.write_job("j1", "unrelated.sh", "#!/bin/sh\necho hi\n")
        rc = self.ug.cmd_register(["b", "t_1", "--job", "j1",
                                   "--metadata", json.dumps(self.metadata())])
        self.assertEqual(rc, 2)
        self.assertIsNone(self.registry.get("b/t_1"))

    def test_register_refuses_missing_or_disabled_cron_reference(self):
        self.add_task("t_1", "scheduled")
        rc = self.ug.cmd_register(["b", "t_1", "--job", "nope",
                                   "--metadata", json.dumps(self.metadata())])
        self.assertEqual(rc, 2)
        self.write_job("j2", "deferred-continuation-tick.sh", TICK_SCRIPT, enabled=False)
        rc = self.ug.cmd_register(["b", "t_1", "--job", "j2",
                                   "--metadata", json.dumps(self.metadata())])
        self.assertEqual(rc, 2)
        self.assertIsNone(self.registry.get("b/t_1"))

    def test_register_refuses_terminal_task(self):
        self.add_task("t_1", "done")
        rc = self.ug.cmd_register(["b", "t_1", "--job", "j1",
                                   "--metadata", json.dumps(self.metadata())])
        self.assertEqual(rc, 2)
        self.assertIsNone(self.registry.get("b/t_1"))


class TestTickLeaseRelease(_Base):
    def test_tick_releases_registered_defer_once_under_lease(self):
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        self.now[0] += 120
        self.tier("cheap")
        self.ug.tick()
        self.assertIn("unblock", self.verbs())
        self.assertEqual(self.registry.get("b/t_1")["status"], "finished")
        self.set_status("t_1", "ready")
        before = len([c for c in self.calls if c[1] == "unblock"])
        self.ug.tick()
        self.assertEqual(len([c for c in self.calls if c[1] == "unblock"]), before)

    def test_tick_holds_a_receiptless_defer_and_says_how_to_adopt_it(self):
        """Pre-registry deferred work is HELD, not released on price.

        Releasing it would spawn the whole parked backlog (13 live cards) the
        moment a cheap window opened — precisely the unaccountable one-shot
        continuation this guard forbids. The alert must name the adopt command,
        so the backlog is migrated deliberately rather than all at once.
        """
        self.add_task("t_1", "scheduled", "defer")
        reports = []
        self.ug.alert = reports.append
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        self.assertTrue(any("legacy-orphan" in r and "b/t_1" in r and "register" in r
                            for r in reports), reports)

    def test_tick_never_resumes_cancelled_completed_or_approval_blocked(self):
        cases = {"cancelled": "cancelled", "done": "cancelled",
                 "blocked": "pending", "approval-blocked": "pending",
                 "approval_blocked": "pending"}
        for i, (status, _) in enumerate(cases.items()):
            self.add_task(f"t_{i}", status, "defer")
            self.register(key=f"b/t_{i}")
        self.now[0] += 120
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        for i, (status, expected) in enumerate(cases.items()):
            with self.subTest(status=status):
                # Terminal cards close their receipt; a BLOCKED card keeps it,
                # because the block can be lifted and cancel() is irreversible.
                self.assertEqual(self.registry.get(f"b/t_{i}")["status"], expected)

    def test_blocked_card_resumes_only_after_the_block_is_cleared(self):
        """The retained receipt is what makes a lifted block resumable."""
        self.add_task("t_1", "blocked", "defer")
        self.register()
        self.now[0] += 120
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        self.assertEqual(self.registry.get("b/t_1")["status"], "pending")
        self.set_status("t_1", "scheduled")
        self.now[0] += 120
        self.ug.tick()
        self.assertIn("unblock", self.verbs())

    def test_tick_reports_orphan_receipt_and_never_releases(self):
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        self.runtime.jobs["j1"] = False
        reports = []
        self.ug.alert = reports.append
        self.now[0] += 120
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        self.assertTrue(any("orphan b/t_1" in r for r in reports))

    def test_quota_backoff_is_persisted_bounded_and_recovers(self):
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        start = self.registry.get("b/t_1")["recheck_at"]
        self.now[0] = start          # the tick only backs off once the window is reached
        self.tier("expensive")
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        row = self.registry.get("b/t_1")
        self.assertGreater(row["recheck_at"], start)
        self.assertLessEqual(row["recheck_at"], row["due_at"])
        first = row["recheck_at"]
        self.now[0] = max(self.now[0], first)
        self.ug.tick()
        second = self.registry.get("b/t_1")["recheck_at"]
        self.assertGreaterEqual(second, first)
        self.assertLessEqual(second - self.now[0], 3600)
        self.now[0] = second + 1
        self.tier("cheap")
        self.ug.tick()
        self.assertIn("unblock", self.verbs())
        self.assertEqual(self.registry.get("b/t_1")["status"], "finished")

    def test_expired_lease_across_restart_is_unknown_and_never_released(self):
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        self.now[0] += 120
        token = self.registry.claim("b/t_1", task_status="scheduled", tier="cheap",
                                    lease_seconds=5)
        self.assertTrue(token)
        reports = []
        self.ug.alert = reports.append
        self.now[0] += 60
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        self.assertEqual(self.registry.get("b/t_1")["status"], "unknown")
        self.assertTrue(any("unknown b/t_1" in r for r in reports))

    def test_failed_unblock_is_unknown_not_retried(self):
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        self.now[0] += 120
        self.kb_rc = 1
        self.ug.tick()
        self.assertEqual(self.verbs().count("unblock"), 1)
        row = self.registry.get("b/t_1")
        self.assertEqual(row["status"], "claimed")
        self.now[0] = row["lease_until"] + 1
        self.ug.tick()
        self.assertEqual(self.verbs().count("unblock"), 1)
        self.assertEqual(self.registry.get("b/t_1")["status"], "unknown")

    def test_tick_never_writes_the_real_profile_state(self):
        real = Path.home() / ".hermes" / "state" / "deferred-continuations.db"
        before = real.stat().st_mtime if real.exists() else None
        self.ug.tick()
        after = real.stat().st_mtime if real.exists() else None
        self.assertEqual(before, after)

    def test_unreadable_board_never_cancels_a_live_receipt(self):
        """A SQL blip is not evidence the card vanished."""
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        self.now[0] += 120
        real_sql = self.ug.sql
        self.ug.sql = lambda board, fn: None  # every board read fails
        try:
            self.ug.tick()
        finally:
            self.ug.sql = real_sql
        self.assertEqual(self.registry.get("b/t_1")["status"], "pending")
        self.assertNotIn("unblock", self.verbs())

    def test_malformed_receipt_key_is_reported_not_dropped(self):
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        with self.registry._db() as conn:
            row = self.registry._get(conn, "b/t_1")
            row["key"] = "../escape"
            self.registry._put(conn, row)
        reports = []
        self.ug.alert = reports.append
        self.ug.tick()
        self.assertTrue(any("malformed continuation key" in r for r in reports))


    def test_registry_outage_holds_defer_instead_of_releasing(self):
        """No registry -> no release, and the tick still runs the rest."""
        self.add_task("t_1", "scheduled", "defer")
        self.register()
        self.now[0] += 120
        reports = []
        self.ug.alert = reports.append

        def boom():
            raise ValueError("registry belongs to a different profile")
        self.ug.continuation_registry = boom
        self.ug.tick()
        self.assertNotIn("unblock", self.verbs())
        self.assertTrue(any("continuation registry unavailable" in r for r in reports))
        self.assertTrue(any("registry is unavailable" in r for r in reports))


    def test_create_prompt_does_not_offer_levels_it_will_refuse(self):
        """`tty_ask` runs for create, which refuses defer/batch: don't offer them."""
        import builtins
        import io
        from contextlib import redirect_stdout
        answers = iter(["defer", "soon"])
        real_input = builtins.input
        builtins.input = lambda prompt="": next(answers)
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                level = self.ug.tty_ask(["create", "work"])
        finally:
            builtins.input = real_input
        self.assertEqual(level, "soon")  # "defer" was rejected at the prompt
        menu = out.getvalue()
        self.assertNotIn("batch —", menu)
        self.assertIn("register", menu)  # tells the operator the real path


if __name__ == "__main__":
    unittest.main()
