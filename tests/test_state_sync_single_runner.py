#!/usr/bin/env python3
"""Role 23-state-sync must have exactly ONE state-sync runner: the systemd timer.

Observed on node-a, 2026-10-11 (twice — the cron-failure-breaker paged after
each ansible run):

    cron-failure-breaker: paused state-sync after 2 consecutive failures
      last error: Script not found:
        /home/fleet/.hermes/profiles/manager/scripts/state-sync.sh

Two independent defects, both in this role:

1. Resolution. A job's relative ``script:`` resolves under
   ``<home>/scripts/`` for the home that OWNS the job. On node-a that home is
   the manager PROFILE (``cron_hermes_home=~/.hermes/profiles/manager``), so
   ``state-sync.sh`` must be installed there. The role copied it to
   ``{{ hermes_home }}/scripts/`` instead, so the job could never resolve it —
   ``last_run`` was ``None``: it had never executed once. (This is the pinned
   debt in tests/test_cron_script_path_contract.py.)

2. Resurrection. Because the registration uses
   ``ensure_cron.py --create-if-missing``, DELETING the broken job does not fix
   anything: the next playbook run recreates it with a fresh id, it fails twice,
   the breaker pauses it, and the operator gets paged again. Measured: the job
   was deleted, an ansible run at 18:45 recreated it at 18:53:10, and the
   breaker paged at ~19:20. A `cron delete` alone is not a fix — the role is.

The systemd path is already the complete, working runner and is IaC-owned via
``config/desired/systemd/``: ``hermes-state-sync.timer`` (daily full sync) plus
``hermes-state-merge.timer`` (30 min). The wrapper's own docstring claims the
cron job "matches systemd/hermes-state-sync.{service,timer}" — it does not; the
timer is daily, the job was */30, and the same script was about to be run by two
mechanisms.

So the fix is to retire the cron registration and let systemd own it. These
assertions are structural (role sources); the behavioural evidence is the
executed converge + the live cron store read-back on the PR.

If 30-minute freshness is wanted, the lever is the TIMER's OnCalendar (one line
in config/desired/systemd/hermes-state-sync.timer) — not a second, duplicate
cron runner.
"""
from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "23-state-sync"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())

CMD_KEYS = ("script", "command", "shell",
            "ansible.builtin.script", "ansible.builtin.command", "ansible.builtin.shell")


def _walk(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("block", "rescue", "always"):
            if key in node:
                yield from _walk(node[key])


def _all_tasks():
    return [t for t in _walk(TASKS) if isinstance(t, dict)]


def _command_text(task) -> str | None:
    for key in task:
        if key in CMD_KEYS:
            value = task[key]
            if isinstance(value, dict):
                return str(value.get("cmd") or value.get("_raw_params") or value)
            return str(value)
    return None


def test_role_still_parses():
    assert isinstance(TASKS, list) and TASKS


def test_role_no_longer_registers_a_state_sync_cron():
    """The registration is the resurrection mechanism — it must be gone.

    Note: this role also manages USER crontab entries via the ansible ``cron:``
    module (namespace ``state-sync:<job>``). Those are not Hermes cron jobs and
    are deliberately not checked here — only ``ensure_cron.py`` registers a
    Hermes job, and only that can be resurrected by ``--create-if-missing``.
    """
    offenders = []
    for task in _all_tasks():
        text = _command_text(task) or ""
        if "ensure_cron.py" in text and "--name state-sync" in text:
            offenders.append(task.get("name"))
    assert offenders == [], (
        "role 23-state-sync still registers a state-sync cron job "
        f"({offenders}) — the systemd timer is the single runner, and this "
        "registration is what recreates the never-runnable job after a delete")


def test_role_does_not_install_a_shim_into_the_wrong_home():
    """The dead wrapper must not be installed into {{ hermes_home }}/scripts."""
    for task in _all_tasks():
        for key in ("copy", "ansible.builtin.copy"):
            module = task.get(key)
            if not isinstance(module, dict):
                continue
            dest = module.get("dest") or ""
            if not isinstance(dest, str):
                continue
            assert "state-sync.sh" not in dest, (
                f"task {task.get('name')!r} still installs the retired "
                f"state-sync cron wrapper into {dest!r}")


def test_role_still_deploys_the_state_twin():
    """Guard the guard: we removed a registration, not the role's real work."""
    names = " ".join((t.get("name") or "") for t in _all_tasks())
    assert "state && live" in names or "state -> live" in names or "SOUL.md" in names, (
        "role 23-state-sync no longer does its state -> live deploy")


def test_systemd_is_the_declared_runner():
    """The single runner is IaC-owned and armed."""
    desired = REPO / "config" / "desired" / "systemd"
    assert (desired / "hermes-state-sync.service").exists(), \
        "config/desired/systemd/hermes-state-sync.service must exist (the runner)"
    assert (desired / "hermes-state-sync.timer").exists(), \
        "config/desired/systemd/hermes-state-sync.timer must exist (the schedule)"
    unit = (desired / "hermes-state-sync.service").read_text()
    assert "state-sync-cron.sh" in unit, \
        "the unit must invoke the repo's state-sync-cron.sh directly (no ~/.hermes shim)"
