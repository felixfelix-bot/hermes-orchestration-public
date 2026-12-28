#!/usr/bin/env python3
"""Tests for cron_store_guard.py — the stranded profile-store guard (t_e2f5577b).

Contract (mirrors cron_script_guard.py):
* Empty stdout == healthy: profile stores hold no ENABLED job.
* Every finding is human-readable and printed for deliver=origin delivery.
* Always exit 0 (a non-zero exit is itself delivered as a cron failure).
* The store the host's scheduler actually ticks (cron_hermes_home) is exempt —
  on node-a that IS a profile store (profiles/manager), so exemption is by
  resolved path, not by directory shape.
"""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUARD = HERE / "cron_store_guard.py"


def run(root: Path, *, live=None, unit=None, home=None):
    # CRON_STORE_GUARD_ROOT is the HERMES root (~/.hermes), not $HOME.
    hermes = root / ".hermes"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(root),
           "CRON_STORE_GUARD_ROOT": str(hermes)}
    if live is not None:
        env["CRON_STORE_GUARD_LIVE"] = str(live)
    if unit is not None:
        env["CRON_STORE_GUARD_UNIT"] = str(unit)
    if home is not None:
        env["HERMES_HOME"] = str(home)
    p = subprocess.run([sys.executable, str(GUARD)], capture_output=True, text=True, env=env)
    return p


def store(root: Path, profile: str, jobs: list) -> Path:
    d = root / ".hermes" / "profiles" / profile / "cron"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "jobs.json"
    p.write_text(json.dumps({"jobs": jobs, "updated_at": "2026-09-25T07:00:00+02:00"},
                            indent=2))
    return p


def job(name="comp-gov", enabled=True, next_run_at="2026-09-25T07:00:00+02:00"):
    return {"id": "9db47a225ab3", "name": name, "enabled": enabled, "no_agent": False,
            "deliver": "origin", "state": "scheduled",
            "schedule": {"kind": "cron", "expr": "*/15 * * * *", "display": "*/15 * * * *"},
            "next_run_at": next_run_at, "last_run_at": None}


def test_healthy_when_no_profile_stores(tmp_path):
    p = run(tmp_path, live=tmp_path / ".hermes" / "cron" / "jobs.json")
    assert p.returncode == 0
    assert p.stdout == ""  # exact: healthy == NO bytes, not just blank-looking


def test_healthy_when_only_disabled_jobs(tmp_path):
    store(tmp_path, "worker-node-b", [job(enabled=False)])
    p = run(tmp_path, live=tmp_path / ".hermes" / "cron" / "jobs.json")
    assert p.returncode == 0
    assert p.stdout == ""  # exact: healthy == NO bytes


def test_live_profile_store_is_exempt(tmp_path):
    """node-a model: profiles/manager IS the ticked store — must stay silent."""
    live = store(tmp_path, "manager", [job()])
    p = run(tmp_path, live=live)
    assert p.returncode == 0
    assert p.stdout == ""  # exact: healthy == NO bytes


def test_enabled_job_in_profile_store_is_stranded(tmp_path):
    stranded = store(tmp_path, "worker-admin", [job(name="comp-gov")])
    p = run(tmp_path, live=tmp_path / ".hermes" / "cron" / "jobs.json")
    assert p.returncode == 0  # always exit 0
    out = p.stdout
    assert "comp-gov" in out
    assert str(stranded) in out
    assert "worker-admin" in out
    assert "never" in out  # states the defect: will never fire
    assert "ensure_cron" in out  # states the fix


def test_stale_next_run_at_is_reported_as_evidence(tmp_path):
    from datetime import datetime, timedelta, timezone
    overdue = (datetime.now(timezone.utc) - timedelta(days=11)).isoformat()
    store(tmp_path, "worker-node-b", [job(name="rp5-shadow-health-check",
                                        next_run_at=overdue)])
    p = run(tmp_path, live=tmp_path / ".hermes" / "cron" / "jobs.json")
    out = p.stdout
    assert "rp5-shadow-health-check" in out
    assert "10d" in out or "11d" in out  # ~11 days overdue as evidence


def test_live_store_resolved_from_deployed_unit_file(tmp_path):
    """Without an explicit env override the guard reads the per-host truth from
    the deployed cron-governance unit (rendered by role 46 from
    {{ cron_hermes_home }}) so a manual run on a divergent host (node-a)
    does not flag the live manager store."""
    live = store(tmp_path, "manager", [job()])
    unit = tmp_path / "cron-governance.service"
    unit.write_text(
        "[Service]\n"
        f"ExecStart={tmp_path}/.hermes/profiles/manager/scripts/cron_agent_guard.py "
        f"--apply --jobs {live}\n")
    store(tmp_path, "worker-admin", [job(name="comp-gov")])  # still stranded
    p = run(tmp_path, unit=unit)
    assert p.returncode == 0
    assert "comp-gov" in p.stdout
    assert "profiles/manager" not in p.stdout  # the live store is not a finding


def test_live_store_fallback_hermes_home_env(tmp_path):
    """No unit, no explicit override: HERMES_HOME (set by the gateway unit and
    by ensure_cron.py) selects the live store — same resolution the scheduler
    uses for script paths (cron_script_guard.hermes_home)."""
    store(tmp_path, "worker-x", [job()])
    p = run(tmp_path, home=tmp_path / ".hermes" / "profiles" / "worker-x")
    assert p.returncode == 0
    assert p.stdout.strip() == ""


def test_fallback_defaults_to_real_hermes_root(tmp_path):
    """Nothing set at all: the default home's store is live (the [all:vars]
    model) — a stranded profile job still reports."""
    (tmp_path / ".hermes" / "cron").mkdir(parents=True)
    (tmp_path / ".hermes" / "cron" / "jobs.json").write_text('{"jobs": []}')
    store(tmp_path, "worker-admin", [job()])
    p = run(tmp_path)
    assert p.returncode == 0
    assert "comp-gov" in p.stdout


def test_multiple_stores_and_jobs_are_all_listed(tmp_path):
    store(tmp_path, "worker-admin", [job(name="a-first"), job(name="a-second")])
    store(tmp_path, "worker-node-b", [job(name="b-third")])
    p = run(tmp_path, live=tmp_path / ".hermes" / "cron" / "jobs.json")
    for name in ("a-first", "a-second", "b-third"):
        assert name in p.stdout


if __name__ == "__main__":
    import tempfile
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            with tempfile.TemporaryDirectory() as td:
                fn(Path(td))
            print("PASS", name)
