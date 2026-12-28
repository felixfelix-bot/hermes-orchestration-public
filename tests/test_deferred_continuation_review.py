"""Regressions found by cold review of the deferred-continuation guard.

Each test names the defect it pins, because every one of these shipped green in
the first draft: the failures were in blast radius, escalation, evidence
binding and honesty — not in the lease mechanics, which were already correct.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "scripts" / "fleet" / "urgency_gate.py"
DC = REPO / "scripts" / "fleet" / "deferred_continuation.py"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dc = _load(DC, "dc_review")


class FakeRuntime:
    def __init__(self, **overrides):
        self.overrides = overrides

    def evidence(self, job_id):
        base = {"profile": "default", "job_id": job_id, "enabled": True,
                "state": "scheduled", "next_run": 10 ** 12, "live": True,
                "home_covered": True, "served_profiles": [],
                "heartbeat_age": 1, "success_age": 1}
        base.update(self.overrides)
        return base


class RegistryRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "c.db"
        self.now = 1000
        self.registry = dc.Registry(self.path, "default", FakeRuntime(), clock=lambda: self.now)

    def register(self, **kw):
        fields = dict(key="b/t_1", checkpoint="cp", scope="s", cost_policy="cheap-only",
                      urgency="defer", owner="operator", due_at=5000, recheck_at=1050,
                      job_id="j1", authorized=True)
        fields.update(kw)
        return self.registry.register(**fields)

    def test_single_profile_gateway_is_not_refused(self):
        """A standalone gateway publishes an EMPTY served_profiles.

        `cron/scheduler_ownership.py:88`: "a single-profile gateway publishes an
        EMPTY served_profiles". Requiring a roster entry made every `register`
        fail closed on every non-multiplex node the role deploys to.
        """
        self.registry.runtime = FakeRuntime(home_covered=True, served_profiles=[])
        row = self.register()
        self.assertEqual(row["status"], "pending")

    def test_a_gateway_serving_another_home_still_fails_closed(self):
        self.registry.runtime = FakeRuntime(home_covered=False, served_profiles=["manager"])
        with self.assertRaises(ValueError):
            self.register()

    def test_audit_probes_scheduler_outside_the_write_lock(self):
        """`audit` used to hold BEGIN IMMEDIATE while shelling out per row.

        Measured ~0.63 s/probe, so 10 receipts held the write lock ~6 s against
        a 10 s busy timeout — register/claim would start failing under load.
        """
        self.register()
        depth = {"open": 0}

        @contextlib.contextmanager
        def counting_db():
            depth["open"] += 1
            try:
                with real_db() as conn:
                    yield conn
            finally:
                depth["open"] -= 1

        seen = []

        def evidence(job_id):
            seen.append(depth["open"])
            return FakeRuntime().evidence(job_id)

        real_db = self.registry._db
        self.registry._db = counting_db
        self.registry.runtime = type("R", (), {"evidence": staticmethod(evidence)})()
        self.registry.audit()
        self.assertEqual(seen, [0], "the scheduler probe ran inside a write transaction")

    def test_escalate_is_one_way_and_never_relaxes_price_policy(self):
        self.register(recheck_at=1050, due_at=1100)
        self.now = 1051
        row = self.registry.escalate("b/t_1")
        self.assertEqual(row["status"], "pending")  # not due yet
        self.now = 1101
        row = self.registry.escalate("b/t_1")
        self.assertEqual(row["status"], "escalated")
        self.assertEqual(row["cost_policy"], "cheap-only")
        self.assertIsNone(self.registry.claim("b/t_1", task_status="scheduled", tier="cheap"))

    def test_deadline_transition_survives_a_concurrent_cancel(self):
        """A stale audit pass must not resurrect a cancelled receipt."""
        self.register(due_at=1100, recheck_at=1050)
        self.registry.cancel("b/t_1")
        self.now = 1200
        self.registry.audit()
        self.assertEqual(self.registry.get("b/t_1")["status"], "cancelled")


class GateRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / ".hermes"
        (self.home / "scripts").mkdir(parents=True)
        (self.home / "cron").mkdir()
        self.ug = _load(GATE, f"urgency_review_{id(self)}")
        self.ug.HERMES_HOME = str(self.home)
        self.ug.LOG = str(self.home / "log")
        self.ug.ALERT_STATE = str(self.home / "alert-dedupe.json")
        self.alerts = []
        self.ug.alert = self.alerts.append

    def job(self, job_id="j1", script="tick.sh", enabled=True, body=None):
        (self.home / "scripts" / script).write_text(
            body if body is not None else "exec python3 urgency_gate.py tick\n")
        (self.home / "cron/jobs.json").write_text(json.dumps({"jobs": [
            {"id": job_id, "enabled": enabled, "state": "scheduled",
             "next_run_at": "2099-01-01T00:00:00+00:00", "script": script}]}))

    def test_a_comment_mentioning_the_tick_is_not_a_continuation(self):
        """Cold review: `echo unrelated` plus a `# ... tick` comment was ACCEPTED."""
        self.job(body="# urgency_gate.py tick mentioned here\necho unrelated\n")
        with self.assertRaises(ValueError):
            self.ug.verify_tick_job("j1")

    def test_a_real_tick_invocation_is_accepted(self):
        self.job()
        self.assertIsNotNone(self.ug.verify_tick_job("j1"))

    def test_a_disabled_job_is_never_a_receipt(self):
        self.job(enabled=False)
        with self.assertRaises(ValueError):
            self.ug.verify_tick_job("j1")


if __name__ == "__main__":
    unittest.main()
