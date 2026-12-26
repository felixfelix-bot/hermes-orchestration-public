#!/usr/bin/env python3
"""Auto-converge for deploy-only repo drift (Phase 2, 2026-10-30)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import repo_drift_check as rdc  # noqa: E402


def _plan(deploy=(), install=(), manual=(), unmapped=()):
    plan = {a: [] for a in rdc.RECONCILE_ACTIONS}
    plan[rdc.ACTION_DEPLOY] = [{"repo_path": p} for p in deploy]
    plan[rdc.ACTION_INSTALL] = [{"repo_path": p} for p in install]
    plan[rdc.ACTION_MANUAL] = [{"repo_path": p} for p in manual]
    plan["unmapped"] = list(unmapped)
    plan["counts"] = {a: len(plan[a]) for a in rdc.RECONCILE_ACTIONS}
    return plan


def _fake_cmd(tmp_path: Path) -> tuple[str, Path]:
    log = tmp_path / "calls.log"
    cmd = tmp_path / "converge.sh"
    cmd.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\n')
    cmd.chmod(0o755)
    return str(cmd), log


def test_deploy_only_converges():
    assert rdc.auto_converge_decision(_plan(deploy=["systemd/x.service"]))[0] == "converge"


def test_install_only_converges():
    assert rdc.auto_converge_decision(_plan(install=["scripts/fleet/x.py"]))[0] == "converge"


def test_manual_edit_refuses():
    status, reason = rdc.auto_converge_decision(
        _plan(deploy=["a"], manual=["scripts/fleet/fleet_secret.py"]))
    assert status == "refuse"
    assert "manual" in reason


def test_unmapped_refuses():
    assert rdc.auto_converge_decision(_plan(unmapped=[{"state": "?"}]))[0] == "refuse"


def test_runtime_blocker_refuses():
    assert rdc.auto_converge_decision(_plan(deploy=["a"]), blockers=1)[0] == "refuse"


def test_noop_when_nothing_deployable():
    assert rdc.auto_converge_decision(_plan())[0] == "noop"


def test_run_is_idempotent_within_ttl(tmp_path):
    cmd, log = _fake_cmd(tmp_path)
    plan = _plan(deploy=["systemd/a.service", "systemd/b.service"])
    stamp = tmp_path / "stamp.json"
    first = rdc.run_auto_converge(plan, playbook="playbook.yml", cmd=cmd,
                                  stamp=stamp, ttl_s=3600, now=1000.0)
    second = rdc.run_auto_converge(plan, playbook="playbook.yml", cmd=cmd,
                                   stamp=stamp, ttl_s=3600, now=1001.0)
    assert first == ("converge", "2 deployable path(s)", True)
    assert second[0] == "skip" and second[2] is False
    assert log.read_text().strip() == "playbook.yml"


def test_changed_plan_enqueues_again(tmp_path):
    cmd, log = _fake_cmd(tmp_path)
    stamp = tmp_path / "stamp.json"
    rdc.run_auto_converge(_plan(deploy=["a"]), playbook="playbook.yml", cmd=cmd,
                          stamp=stamp, ttl_s=3600, now=1000.0)
    third = rdc.run_auto_converge(_plan(deploy=["b"]), playbook="playbook.yml",
                                  cmd=cmd, stamp=stamp, ttl_s=3600, now=1001.0)
    assert third[0] == "converge"
    assert len(log.read_text().splitlines()) == 2


def test_enqueue_failure_is_error(tmp_path):
    cmd = tmp_path / "fail.sh"
    cmd.write_text("#!/bin/sh\nexit 3\n")
    cmd.chmod(0o755)
    status, detail, enq = rdc.run_auto_converge(
        _plan(deploy=["a"]), playbook="playbook.yml", cmd=str(cmd),
        stamp=tmp_path / "s.json", ttl_s=3600, now=1.0)
    assert status == "error" and enq is False


def test_refuse_does_not_enqueue(tmp_path):
    cmd, log = _fake_cmd(tmp_path)
    status, _, enq = rdc.run_auto_converge(
        _plan(deploy=["a"], manual=["b"]), playbook="playbook.yml", cmd=cmd,
        stamp=tmp_path / "s.json", ttl_s=3600, now=1.0)
    assert status == "refuse" and enq is False
    assert not log.exists()


def test_units_and_role_wiring():
    for d in ("systemd", "config/desired/systemd"):
        assert (ROOT / d / "repo-drift-converge.service").is_file()
        assert (ROOT / d / "repo-drift-converge.timer").is_file()
    role = (ROOT / "roles/23-state-sync/tasks/main.yml").read_text()
    assert "repo-drift-converge.timer" in role
