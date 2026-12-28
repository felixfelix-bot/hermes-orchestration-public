"""Tests for the cron permission/resource guard (cron_guard.py)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import cron_guard as cg  # noqa: E402


@pytest.fixture()
def guard(tmp_path, monkeypatch):
    policy = {
        "version": 1,
        "mode": "enforce",
        "defaults": {
            "monitor": {"allow": True},
            "llm": {"require_approval": True, "max_runs_per_day": 1},
            "heavy": {
                "require_approval": True,
                "max_load_per_cpu": 0.8,
                "min_mem_available_mb": 1024,
                "min_disk_free_gb": 10,
                "max_runs_per_day": 0,
            },
            "unknown": {"allow": False},
        },
        "jobs": {
            "llm-job": {"class": "llm", "require_approval": True,
                        "max_runs_per_day": 1},
            "heavy-job": {"class": "heavy", "require_approval": True},
            "safe-heavy": {"class": "heavy", "require_approval": False,
                           "load_exempt": True},
            "pattern-job": {"class": "heavy", "require_approval": True,
                            "match": ["dangerous-scan"]},
        },
    }
    p = tmp_path / "cron_policy.json"
    p.write_text(json.dumps(policy))
    monkeypatch.setattr(cg, "POLICY", p)
    monkeypatch.setattr(cg, "APPROVALS", tmp_path / "approved")
    monkeypatch.setattr(cg, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(cg, "LOG", tmp_path / "guard.jsonl")
    monkeypatch.setenv("CRON_GUARD_LOAD", "0.1")
    monkeypatch.setenv("CRON_GUARD_MEM_MB", "4096")
    monkeypatch.setenv("CRON_GUARD_DISK_GB", "100")
    return cg


def _approve(guard, job, runs=1, ttl=3600):
    guard._write_json(guard._approval_path(job), {
        "job": job, "expires": guard._now() + ttl, "runs_left": runs,
        "reason": "test", "approved_by": "test",
    })


def test_monitor_allowed(guard):
    allow, cls, reason, _ = guard.evaluate("health", "monitor")
    assert allow and cls == "monitor"


def test_unknown_denied(guard):
    allow, cls, reason, _ = guard.evaluate("mystery", "unknown")
    assert not allow and "default deny" in reason


def test_llm_requires_approval(guard):
    allow, _, reason, _ = guard.evaluate("llm-job", "llm")
    assert not allow and "approval" in reason


def test_llm_approval_is_consumed(guard):
    _approve(guard, "llm-job", runs=1)
    allow, _, _, _ = guard.evaluate("llm-job", "llm")
    assert allow
    allow2, _, reason2, _ = guard.evaluate("llm-job", "llm")
    assert not allow2 and ("exhausted" in reason2 or "approval" in reason2)


def test_llm_daily_run_budget(guard):
    # Two approvals do not bypass max_runs_per_day=1.
    _approve(guard, "llm-job", runs=1)
    assert guard.evaluate("llm-job", "llm")[0]
    _approve(guard, "llm-job", runs=1)
    allow, _, reason, _ = guard.evaluate("llm-job", "llm")
    assert not allow and "budget" in reason


def test_heavy_denied_under_load(guard, monkeypatch):
    monkeypatch.setenv("CRON_GUARD_LOAD", "8")
    # 8 cores -> 1.0/cpu; fixture uses os.cpu_count(), so force a low core count
    monkeypatch.setattr(guard.os, "cpu_count", lambda: 4)
    _approve(guard, "heavy-job")
    allow, _, reason, _ = guard.evaluate("heavy-job", "heavy")
    assert not allow and "load" in reason


def test_heavy_allowed_with_headroom_and_approval(guard):
    _approve(guard, "heavy-job")
    allow, cls, reason, _ = guard.evaluate("heavy-job", "heavy")
    assert allow and cls == "heavy"


def test_safe_heavy_load_exempt_without_approval(guard, monkeypatch):
    monkeypatch.setenv("CRON_GUARD_LOAD", "100")
    monkeypatch.setattr(guard.os, "cpu_count", lambda: 4)
    allow, _, _, _ = guard.evaluate("safe-heavy", "heavy")
    assert allow


def test_pattern_classification(guard):
    allow, cls, reason, _ = guard.evaluate(
        "sh", "auto", "/bin/sh -c dangerous-scan --all")
    assert not allow and cls == "heavy" and "approval" in reason


def test_report_mode_allows_but_marks(guard, monkeypatch):
    p = json.loads(guard.POLICY.read_text())
    p["mode"] = "report"
    guard.POLICY.write_text(json.dumps(p))
    allow, cls, reason, _ = guard.evaluate("llm-job", "llm")
    assert allow and reason == "report-mode"


def test_approve_revoke_roundtrip(guard):
    args = type("A", (), {
        "job": "heavy-job", "cls": "heavy", "ttl": "1h", "runs": 2,
        "reason": "test", "by": "tester",
    })()
    assert guard._cmd_approve(args) == 0
    rec = json.loads(guard._approval_path("heavy-job").read_text())
    assert rec["runs_left"] == 2
    assert guard._cmd_revoke(args) == 0
    assert not guard._approval_path("heavy-job").exists()


def test_run_executes_and_propagates_exit(guard):
    rc = guard.main(["run", "--job", "health", "--class", "monitor",
                     "--", "/bin/sh", "-c", "exit 7"])
    assert rc == 7


def test_run_denied_is_a_silent_skip(guard):
    rc = guard.main(["run", "--job", "llm-job", "--class", "llm",
                     "--", "/bin/sh", "-c", "exit 7"])
    assert rc == 0
