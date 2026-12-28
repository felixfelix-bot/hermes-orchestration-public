"""Durable continuation metadata; fixture runtime evidence never schedules work."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "scripts/fleet/deferred_continuation.py"


def load_module():
    if not MODULE.exists():
        return None
    spec = importlib.util.spec_from_file_location("deferred_continuation", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dc = load_module()


class Runtime:
    def evidence(self, job_id):
        return {"profile": "default", "job_id": job_id, "enabled": True,
                "state": "scheduled", "next_run": 1100, "live": True,
                "served_profiles": ["default"], "heartbeat_age": 1,
                "success_age": 1}


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(dc, "deferred continuation registry is missing")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "continuations.db"
        self.now = 1000
        self.runtime = Runtime()
        self.registry = dc.Registry(self.path, "default", self.runtime, clock=lambda: self.now)

    def register(self, **overrides):
        fields = dict(key="board/t_1", checkpoint="Reviewed A; next verify B.",
                      scope="Verify B only", cost_policy="cheap-only", urgency="defer",
                      owner="operator", due_at=2000, recheck_at=1050,
                      job_id="job-1", authorized=True)
        fields.update(overrides)
        return self.registry.register(**fields)

    def test_registration_rejects_missing_authority_metadata_and_dead_runtime(self):
        for fields in ({"authorized": False}, {"checkpoint": " "}, {"scope": ""},
                       {"owner": ""}, {"cost_policy": "paid"}, {"urgency": "now"},
                       {"due_at": 999}, {"recheck_at": 2001}, {"due_at": float("nan")}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.register(**fields)
        good = self.runtime.evidence("job-1")
        for fields in ({"enabled": False}, {"state": "completed"}, {"live": False},
                       {"heartbeat_age": 301}, {"success_age": None},
                       {"served_profiles": []}, {"profile": "manager"},
                       {"next_run": 999}, {"next_run": None}, {"job_id": "other"}):
            self.runtime.evidence = lambda job_id, f=fields: dict(good, **f)
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.register()
        self.assertIsNone(self.registry.get("board/t_1"))

    def test_claim_is_durable_deduplicated_and_expired_lease_is_unknown(self):
        self.register()
        self.now = 1051
        token = self.registry.claim("board/t_1", task_status="scheduled", tier="cheap", lease_seconds=10)
        self.assertTrue(token)
        other = dc.Registry(self.path, "default", self.runtime, clock=lambda: self.now)
        self.assertIsNone(other.claim("board/t_1", task_status="scheduled", tier="cheap"))
        self.now = 1062
        self.assertIsNone(other.claim("board/t_1", task_status="scheduled", tier="cheap"))
        self.assertEqual(other.get("board/t_1")["status"], "unknown")
        self.now = 1000
        self.register()
        self.assertEqual(other.get("board/t_1")["status"], "unknown")
        with self.assertRaises(ValueError):
            self.register(scope="Different scope")

    def test_claim_fails_closed_for_terminal_approval_price_deadline_and_scheduler(self):
        self.register()
        self.assertIsNone(self.registry.claim("board/t_1", task_status="scheduled", tier="cheap"))
        self.now = 1051
        for status in ("done", "cancelled", "blocked", "approval-blocked", "running", "unknown"):
            self.assertIsNone(self.registry.claim("board/t_1", task_status=status, tier="cheap"))
        for tier in ("medium", "expensive", None):
            self.assertIsNone(self.registry.claim("board/t_1", task_status="scheduled", tier=tier))
        self.runtime.evidence = lambda job_id: {}
        with self.assertRaises(ValueError):
            self.registry.claim("board/t_1", task_status="scheduled", tier="cheap")
        self.now = 2001
        self.assertIsNone(self.registry.claim("board/t_1", task_status="scheduled", tier="cheap"))
        self.assertEqual(self.registry.get("board/t_1")["status"], "escalated")
        self.assertEqual(self.registry.get("board/t_1")["cost_policy"], "cheap-only")

    def test_quota_retry_requires_no_dispatch_proof_and_recovers_after_restart(self):
        self.register()
        self.now = 1051
        token = self.registry.claim("board/t_1", task_status="scheduled", tier="cheap")
        with self.assertRaises(ValueError):
            self.registry.retry("board/t_1", token, reason="quota", delay=30)
        self.registry.retry("board/t_1", token, reason="quota", delay=30, definitely_not_dispatched=True)
        self.assertEqual(self.registry.get("board/t_1")["recheck_at"], 1081)
        other = dc.Registry(self.path, "default", self.runtime, clock=lambda: self.now)
        self.assertIsNone(other.claim("board/t_1", task_status="scheduled", tier="cheap"))
        self.now = 1082
        second = other.claim("board/t_1", task_status="scheduled", tier="cheap")
        self.assertNotEqual(token, second)
        with self.assertRaises(ValueError):
            other.finish("board/t_1", token)
        other.finish("board/t_1", second)
        other.finish("board/t_1", second)
        self.assertIsNone(other.claim("board/t_1", task_status="scheduled", tier="cheap"))

    def test_cancel_and_retry_delay_bounds(self):
        self.register()
        self.now = 1051
        token = self.registry.claim("board/t_1", task_status="scheduled", tier="cheap")
        for delay in (0, -1, 3601, float("nan")):
            with self.assertRaises(ValueError):
                self.registry.retry("board/t_1", token, reason="quota", delay=delay, definitely_not_dispatched=True)
        self.registry.cancel("board/t_1")
        with self.assertRaises(ValueError):
            self.registry.finish("board/t_1", token)
        self.assertIsNone(self.registry.claim("board/t_1", task_status="scheduled", tier="cheap"))

    def test_watchdog_reports_orphans_expired_leases_and_deadlines(self):
        self.register()
        self.assertEqual(self.registry.audit(), [])
        self.runtime.evidence = lambda job_id: {}
        self.assertEqual(self.registry.audit()[0]["reason"], "orphan")
        self.runtime = Runtime()
        self.registry.runtime = self.runtime
        self.now = 1051
        self.registry.claim("board/t_1", task_status="scheduled", tier="cheap", lease_seconds=1)
        self.now = 1053
        self.assertEqual(self.registry.audit()[0]["reason"], "unknown")
        self.register(key="board/t_2", recheck_at=1060)
        self.now = 2001
        reports = {r["key"]: r["reason"] for r in self.registry.audit()}
        self.assertEqual(reports["board/t_2"], "deadline")
        self.registry.cancel("board/t_1")
        self.assertNotIn("board/t_1", [r["key"] for r in self.registry.audit()])

    def test_registry_cannot_be_reopened_under_a_different_profile(self):
        self.register()
        with self.assertRaises(ValueError):
            dc.Registry(self.path, "manager", self.runtime)

    def test_registration_persists_actual_checkpoint_across_restart(self):
        self.register()
        other = dc.Registry(self.path, "default", self.runtime, clock=lambda: self.now)
        row = other.get("board/t_1")
        self.assertEqual(row["checkpoint"], "Reviewed A; next verify B.")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["job_id"], "job-1")


class RuntimeAdapterTests(unittest.TestCase):
    def test_adapter_reads_profile_job_and_actual_scheduler_apis_without_mutations(self):
        import json
        import sys
        import time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / "cron").mkdir(parents=True)
            jobs = [{"id": "j1", "enabled": True, "state": "scheduled",
                     "next_run_at": "2099-01-01T00:00:00+00:00"}]
            (home / "cron/jobs.json").write_text(json.dumps({"jobs": jobs}))
            (root / "cron").mkdir()
            (root / "cron/__init__.py").write_text("")
            (root / "cron/jobs.py").write_text(
                "from contextlib import nullcontext\n"
                "def use_cron_store(home): return nullcontext()\n"
                "def get_ticker_heartbeat_age(): return 1\n"
                "def get_ticker_success_age(): return 2\n")
            (root / "cron/scheduler_ownership.py").write_text(
                "def live_gateway_ticking(home): return None\n")
            (root / "gateway").mkdir()
            (root / "gateway/__init__.py").write_text("")
            (root / "gateway/host_rendezvous.py").write_text(
                "from types import SimpleNamespace\nROLE_GATEWAY='gateway'\n"
                "def read_record(role): return SimpleNamespace(pid=123, create_time=99, profiles=['default'])\n"
                "def liveness_is_proven(record): return True\n")
            runtime = dc.HermesRuntime(home, "default", runtime_root=root, python=sys.executable)
            before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            e = runtime.evidence("j1")
            self.assertTrue(e["live"])
            self.assertEqual(e["profile"], "default")
            self.assertEqual(e["heartbeat_age"], 1)
            self.assertEqual(e["success_age"], 2)
            self.assertGreater(e["next_run"], time.time())
            self.assertEqual(e["job_id"], "j1")
            self.assertEqual(before, {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()})
            with self.assertRaises(ValueError):
                runtime.evidence("absent")
            (home / "cron/jobs.json").write_text("bad json")
            with self.assertRaises(ValueError):
                runtime.evidence("j1")


if __name__ == "__main__":
    unittest.main()
