"""Tests for scripts/fleet/apply_cost_hold.py (idempotent wrapper binding)."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "ach", ROOT / "scripts" / "fleet" / "apply_cost_hold.py")
ach = importlib.util.module_from_spec(spec)
sys.modules["ach"] = ach
spec.loader.exec_module(ach)


def test_jobs_map_coerces():
    assert ach.jobs_map({"jobs": {"abc": "costhold-x.sh"}}) == {"abc": "costhold-x.sh"}
    assert ach.jobs_map({}) == {}


def test_noop_when_already_bound(tmp_path, monkeypatch):
    policy = tmp_path / "p.json"
    policy.write_text(json.dumps({"jobs": {"abc": "costhold-x.sh"}}))
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": [{"id": "abc", "script": "costhold-x.sh"}]}))
    called = []

    def fake_run(*a, **k):  # pragma: no cover - must not be called
        called.append(a)
        raise AssertionError("hermes must not be invoked when already bound")

    monkeypatch.setattr(ach.subprocess, "run", fake_run)
    assert ach.main(["--policy", str(policy), "--jobs", str(jobs)]) == 0
    assert called == []


def test_missing_job_is_skipped(tmp_path, monkeypatch):
    policy = tmp_path / "p.json"
    policy.write_text(json.dumps({"jobs": {"gone": "costhold-x.sh"}}))
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": []}))
    monkeypatch.setattr(ach.subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    assert ach.main(["--policy", str(policy), "--jobs", str(jobs)]) == 0
