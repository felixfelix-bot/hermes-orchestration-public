"""Role 44 contract (docs/PLAN-kalman-all-nodes.md).

The Kalman resource-pressure predictor engine was installed by a role that only
lived in `playbook-governance.yml`, so the routine converge
(`playbook.yml` / `playbook-node.yml`) never reached it and the engine was
missing on every node. The role also registered a job for a script that does not
exist. These assert the IaC shape that fixes both: the engine is installed (and
its absence is fatal, not swallowed), the role registers no cron of its own, and
the role is wired into the playbooks that converge nodes.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "44-resource-pressure-kalman"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
NODE_PLAYBOOK = (ROOT / "playbook-node.yml").read_text()
MAIN_PLAYBOOK = (ROOT / "playbook.yml").read_text()
ENGINE = ROOT / "scripts" / "engine" / "multi_resource_kalman.py"


def _copy_tasks() -> list[dict]:
    return [t for t in yaml.safe_load(TASKS) if isinstance(t, dict) and "copy" in t]


def test_engine_source_exists():
    assert ENGINE.is_file(), "the predictor engine source the role installs is missing"


def test_role_installs_the_engine_at_its_import_path():
    assert "engine/multi_resource_kalman.py" in TASKS
    assert "{{ hermes_home }}/scripts/multi_resource_kalman.py" in TASKS


def test_engine_install_does_not_swallow_failure():
    copies = _copy_tasks()
    assert copies, "role 44 no longer installs anything"
    for task in copies:
        assert "failed_when" not in task, (
            "a copy with failed_when swallows a failed install and disables burn "
            "prediction silently (t_c33719b8 class)")
    assert "assert:" in TASKS, "the role must fail loudly when the engine is missing"


def test_role_registers_no_cron_of_its_own():
    # cadence belongs to role 23's fleet-resource-collector.timer. The ban is on
    # the task argument, not the comments that explain the defect.
    code_lines = [ln for ln in TASKS.splitlines() if not ln.lstrip().startswith("#")]
    assert not any("ensure_cron.py" in ln for ln in code_lines)
    assert not any("system-resource-collect" in ln for ln in code_lines), (
        "the phantom `system-resource-collect` job must not come back")


def test_role_is_wired_into_the_uniform_node_playbook():
    assert "44-resource-pressure-kalman" in NODE_PLAYBOOK, (
        "role 44 is not in playbook-node.yml — a fresh node would again miss the "
        "predictor engine")
    assert "tags: [resource_kalman]" in NODE_PLAYBOOK, (
        "role 44 must carry a tag so it can be deployed in isolation")


def test_role_is_wired_into_the_multihost_playbook():
    assert "44-resource-pressure-kalman" in MAIN_PLAYBOOK, (
        "role 44 is not in playbook.yml — the `make ansible` / bootstrap path "
        "would miss it (the roles 52/53 defect, repeated)")


def test_import_guard_is_fail_closed_under_the_fork_venv():
    # must probe the venv (owns numpy), not system python3
    assert "hermes-agent/venv/bin/python" in TASKS
    assert "import numpy, multi_resource_kalman" in TASKS
    # and its failure must be fatal (kalman_dispatch_required default true)
    assert "kalman_dispatch_required" in TASKS
    defaults = (ROLE / "defaults" / "main.yml").read_text()
    assert "kalman_dispatch_required: true" in defaults


def test_predictor_engine_imports():
    proc = subprocess.run(
        [sys.executable, "-c", "import multi_resource_kalman"],
        cwd=str(ENGINE.parent),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"multi_resource_kalman failed to import:\n{proc.stderr}"
