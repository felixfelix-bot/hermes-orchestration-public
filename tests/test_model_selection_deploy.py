#!/usr/bin/env python3
"""Deploy-ownership contract for shared model ranking + audit tools."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _role81_tasks():
    return yaml.safe_load(
        (ROOT / "roles/81-kanban-classifier/tasks/main.yml").read_text())


def _role81_installed_src():
    out = set()
    for task in _role81_tasks() or []:
        if not isinstance(task, dict):
            continue
        copy = task.get("ansible.builtin.copy") or task.get("copy")
        src = (copy or {}).get("src") if isinstance(copy, dict) else None
        if src and "scripts/engine/src/" in str(src):
            loop = task.get("loop") or []
            out.update(str(x) for x in loop)
    return out


def _role81_installed_fleet():
    out = set()
    for task in _role81_tasks() or []:
        if not isinstance(task, dict):
            continue
        copy = task.get("ansible.builtin.copy") or task.get("copy")
        src = (copy or {}).get("src") if isinstance(copy, dict) else None
        if src and "scripts/fleet/" in str(src):
            loop = task.get("loop") or []
            out.update(str(x) for x in loop)
    return out


def test_shared_ranker_and_kalman_audit_have_deploy_owners():
    assert "model_ranking.py" in _role81_installed_src()
    assert "kalman_state_audit.py" in _role81_installed_fleet()
    assert "kev_backends.py" in _role81_installed_fleet()
    # role 29 bundles the whole engine src/ directory (model_ranking lives there)
    role29 = (ROOT / "roles/29-live-router/tasks/main.yml").read_text()
    assert "repo_dir }}/scripts/engine/src/" in role29
    assert (ROOT / "scripts/engine/src/model_ranking.py").is_file()


def test_router_auto_guard_tracks_shared_ranker_and_quality_config():
    text = (ROOT / "scripts/fleet/router_auto_guard.py").read_text()
    assert "state/fleet/model_benchmarks.yaml" in text
    assert "scripts/engine/src/model_ranking.py" in text
    assert "apply_snapshot_dominance" in text
    bench = yaml.safe_load(
        (ROOT / "state/fleet/model_benchmarks.yaml").read_text())
    for model in ("deepseek/deepseek-v4.1-flash-1214",
                  "deepseek/deepseek-v4.1-flash-1017",
                  "deepseek/deepseek-flash"):
        q = bench["models"][model]["quality_scores"]
        assert q["method"] == "hard_canary_pass_rate_v1"


def test_role29_drift_guard_runs_controller_side_hash_compare():
    text = (ROOT / "roles/29-live-router/tasks/main.yml").read_text()
    assert "Stat deployed Fleet auto files (drift guard)" in text
    assert "Assert deployed Fleet auto files match repo (drift guard)" in text
    assert "python3 {{ repo_dir }}/scripts/fleet/router_auto_guard.py" not in text
    assert "scripts/engine/src/model_ranking.py" in text
    assert "rstrip=False" in text


def test_kev_local_provision_script_is_deployable_and_cpu_sized():
    script = ROOT / "scripts/fleet/provision_kev_local.sh"
    assert script.is_file() and script.stat().st_mode & 0o111
    text = script.read_text()
    assert "kev.serve" in text and "kev-0.8b" in text
    assert "KEV_DEVICE:-cpu" in text
    role = (ROOT / "roles/81-kanban-classifier/tasks/main.yml").read_text()
    assert "provision_kev_local.sh" in role
