"""Layer 1 (PLAN-router-monitor-integrity-2026-09-27) — tests for
``scripts/governance/monitor_registry_reconcile.py``.

The registry is declarative; this script is the only thing that can turn an
existing live job's delivery target around (ensure_cron.py only creates).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "governance" / "monitor_registry_reconcile.py"


def write_registry(path: Path, rows: list) -> Path:
    path.write_text(json.dumps({"_meta": {}, "monitors": rows}, indent=1))
    return path


def write_jobs(path: Path, jobs: list) -> Path:
    path.write_text(json.dumps({"jobs": jobs, "updated_at": "x"}, indent=1))
    return path


def fake_hermes(tmp_path: Path) -> Path:
    """A stub `hermes` that records its argv (no live store is ever touched)."""
    log = tmp_path / "hermes-calls.log"
    stub = tmp_path / "hermes"
    stub.write_text(f"#!/bin/bash\necho \"$@\" >> {log}\nexit 0\n")
    stub.chmod(0o755)
    return stub


def row(name, **kw):
    base = {"name": name, "script": "x.py", "schedule": "*/10 * * * *",
            "cadence_minutes": 10, "kind": "monitor", "deliver": "origin",
            "deliver_expectation": "operator", "fixture": "f.json",
            "last_verified": "2026-09-27", "disposition": "active",
            "verified_live": True, "enabled": True, "job_id": "j",
            "registered_by": "roles/52-monitor-integrity", "note": ""}
    base.update(kw)
    return base


def run(tmp_path, rows, jobs, *extra):
    reg = write_registry(tmp_path / "registry.json", rows)
    jf = write_jobs(tmp_path / "jobs.json", jobs)
    stub = fake_hermes(tmp_path)
    cmd = [sys.executable, str(SCRIPT), "--registry", str(reg), "--jobs", str(jf),
           "--hermes-bin", str(stub), *extra]
    return subprocess.run(cmd, capture_output=True, text=True), tmp_path / "hermes-calls.log"


def test_dry_run_plans_without_touching_the_store(tmp_path):
    p, log = run(tmp_path, [row("m")], [{"id": "abc", "name": "m", "deliver": "local"}])
    assert p.returncode == 0, p.stdout + p.stderr
    assert "plan: edit-deliver" in p.stdout
    assert "dry-run" in p.stdout
    assert not log.exists(), "dry-run must not call the hermes CLI"


def test_apply_fixes_a_local_delivery(tmp_path):
    p, log = run(tmp_path, [row("m")],
                 [{"id": "abc", "name": "m", "deliver": "local"}], "--apply")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "applied: edit-deliver" in p.stdout
    calls = log.read_text().strip().splitlines()
    assert calls == ["cron edit abc --deliver origin"], calls


def test_retired_row_removes_the_live_job(tmp_path):
    p, log = run(tmp_path,
                 [row("gone", disposition="retired", note="frozen 2026-09-10")],
                 [{"id": "zzz", "name": "gone", "deliver": "origin", "enabled": False}],
                 "--apply")
    assert p.returncode == 0
    assert log.read_text().strip() == "cron remove zzz"


def test_second_run_is_a_noop(tmp_path):
    """Idempotence: after convergence the plan is empty (deploy twice, changed=0)."""
    reg = write_registry(tmp_path / "registry.json", [row("m")])
    jf = write_jobs(tmp_path / "jobs.json",
                    [{"id": "abc", "name": "m", "deliver": "origin"}])
    stub = fake_hermes(tmp_path)
    p = subprocess.run([sys.executable, str(SCRIPT), "--registry", str(reg),
                        "--jobs", str(jf), "--hermes-bin", str(stub), "--apply"],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "no changes" in p.stdout
    assert not (tmp_path / "hermes-calls.log").exists()


def test_missing_store_is_not_an_error(tmp_path):
    """A fresh machine has no cron store yet: the role must not fail there."""
    reg = write_registry(tmp_path / "registry.json", [row("m")])
    p = subprocess.run([sys.executable, str(SCRIPT), "--registry", str(reg),
                        "--jobs", str(tmp_path / "nope.json")],
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    assert "no cron store" in p.stderr


def test_failed_cli_call_exits_nonzero(tmp_path):
    reg = write_registry(tmp_path / "registry.json", [row("m")])
    jf = write_jobs(tmp_path / "jobs.json", [{"id": "abc", "name": "m", "deliver": "local"}])
    stub = tmp_path / "hermes"
    stub.write_text("#!/bin/bash\nexit 3\n")
    stub.chmod(0o755)
    p = subprocess.run([sys.executable, str(SCRIPT), "--registry", str(reg),
                        "--jobs", str(jf), "--hermes-bin", str(stub), "--apply"],
                       capture_output=True, text=True)
    assert p.returncode == 1
    assert "failed: edit-deliver" in p.stderr


def test_real_registry_has_no_unplanned_monitor_delivery(tmp_path):
    """Against the committed registry + the real live store, the only planned
    actions are the six dark-monitor dispositions (plus nothing else)."""
    reg = ROOT / "state" / "fleet" / "monitor_registry.json"
    live = Path.home() / ".hermes" / "profiles" / "manager" / "cron" / "jobs.json"
    if not live.exists():
        return  # no live store on this machine: nothing to assert
    p = subprocess.run([sys.executable, str(SCRIPT), "--registry", str(reg),
                        "--jobs", str(live), "--json"], capture_output=True, text=True)
    actions = json.loads(p.stdout)
    names = {a["name"] for a in actions}
    assert names <= {"Pricing health monitor", "kalman-retune", "funding-price-watch",
                     "provider-funded-watch", "deepseek-pricing-watch",
                     "cheap-provider-hunt"}, names
