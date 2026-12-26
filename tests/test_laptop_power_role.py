#!/usr/bin/env python3
"""Contract tests for roles/68-laptop-power (config-as-code, not prose).

The operator asked that closing a fleet laptop's lid must NOT suspend it, and
that this be part of the IaC deploy (`playbook-node.yml`) for ALL laptops, so it
is guarded by the `fleet_laptop` host flag (data, ADR-012): non-laptops no-op.

Two layers are pinned because a live GNOME session's `gsd-power` holds the logind
lid-switch inhibitor and would override `HandleLidSwitch`:
  * systemd-logind drop-in     (boot / headless / pre-login)
  * GNOME system-dconf default (any logged-in desktop user)
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "68-laptop-power"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
HANDLERS = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
LOGIND = (ROLE / "templates" / "99-hermes-lid.conf.j2").read_text()
DCONF = (ROLE / "templates" / "dconf-hermes-lid.j2").read_text()
PLAYBOOK = (ROOT / "playbook-node.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()


def _all_tasks() -> list[dict]:
    out: list[dict] = []

    def walk(tasks):
        for task in tasks:
            if isinstance(task, dict):
                out.append(task)
                if "block" in task:
                    walk(task["block"])

    walk(TASKS)
    return out


def _task(fragment: str) -> dict:
    for task in _all_tasks():
        if fragment.lower() in (task.get("name") or "").lower():
            return task
    raise AssertionError(f"no task matching {fragment!r}")


def _handler(fragment: str) -> dict:
    for handler in HANDLERS:
        if fragment.lower() in (handler.get("name") or "").lower():
            return handler
    raise AssertionError(f"no handler matching {fragment!r}")


# --------------------------------------------------------------------------- #
# layout
# --------------------------------------------------------------------------- #
def test_role_layout():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "handlers/main.yml",
        "templates/99-hermes-lid.conf.j2",
        "templates/dconf-hermes-lid.j2",
        "README.md",
    ):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


# --------------------------------------------------------------------------- #
# data-driven guard (ADR-012): laptops only
# --------------------------------------------------------------------------- #
def test_guard_is_fleet_laptop_data():
    assert "fleet_laptop" in DEFAULTS["laptop_power_enabled"]
    assert "fleet_laptop=true" in INVENTORY, "node-a must be flagged a laptop"


def test_role_is_in_the_uniform_node_playbook():
    assert "68-laptop-power" in PLAYBOOK


# --------------------------------------------------------------------------- #
# layer 1: systemd-logind
# --------------------------------------------------------------------------- #
def test_logind_ignores_lid_close_and_idle():
    for key in (
        "HandleLidSwitch",
        "HandleLidSwitchExternalPower",
        "HandleLidSwitchDocked",
    ):
        assert f"{key}={{{{ laptop_lid_action }}}}" in LOGIND
    assert "IdleAction=ignore" in LOGIND
    assert DEFAULTS["laptop_lid_action"] == "ignore"


def test_logind_task_guarded_and_restarts_when_stale():
    # The drop-in alone is not enough: systemd-logind reads logind.conf only at
    # start, so the role must restart a daemon that predates the drop-in.
    task = _task("logind drop-in")
    assert "laptop_power_enabled" in str(task.get("when"))
    restart = _task("loaded the current lid policy")
    assert "laptop_power_enabled" in str(restart.get("when"))
    assert "systemd-logind" in str(restart.get("shell") or restart.get("ansible.builtin.shell"))


# --------------------------------------------------------------------------- #
# layer 2: GNOME system-dconf
# --------------------------------------------------------------------------- #
def test_dconf_suppresses_lid_and_idle_in_gnome():
    for key in (
        "lid-close-ac-action",
        "lid-close-battery-action",
        "sleep-inactive-ac-type",
        "sleep-inactive-battery-type",
    ):
        assert f"{key}='nothing'" in DCONF, f"{key} not pinned"


def test_dconf_tasks_are_guarded_and_present_the_local_db():
    assert "/etc/dconf/db/local.d" in str(_task("GNOME lid/idle dconf defaults"))
    profile = _task("dconf profile")
    assert "system-db:local" in str(profile)


# --------------------------------------------------------------------------- #
# target-user hygiene (controller literal must never appear in a role)
# --------------------------------------------------------------------------- #
def test_no_controller_user_literal_in_role():
    for f in ROLE.rglob("*"):
        if f.suffix not in (".yml", ".yaml", ".j2", ".md"):
            continue
        for line in f.read_text(errors="ignore").splitlines():
            assert "fleet" not in line.split("#", 1)[0], f
