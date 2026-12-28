#!/usr/bin/env python3
"""Render the snapshot unit from role defaults (config-as-code drift gate).

The unit is generated, so a plain copy-based drift check cannot see it. This
test renders the real Jinja template with the real role defaults and asserts the
result is a concrete, numeric systemd unit — catching a broken template, a
missing var, or a value that never made it from the budget into the unit.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml
from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = yaml.safe_load((ROOT / "roles" / "23-state-health"
                           / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROOT / "roles" / "23-state-health"
                        / "tasks" / "main.yml").read_text())
BUDGET = json.loads((ROOT / "state" / "fleet" / "disk_budget.json").read_text())
UNIT_J2 = (ROOT / "systemd" / "state-db-snapshot.service.j2").read_text()


def _render() -> str:
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
    return env.from_string(UNIT_J2).render(**DEFAULTS)


def test_template_renders_without_unresolved_jinja():
    out = _render()
    assert "{{" not in out and "}}" not in out, "unresolved Jinja in rendered unit"
    assert out.startswith("[Unit]")


def test_rendered_unit_carries_the_budget_values():
    out = _render()
    assert (f"STATE_DB_SNAPSHOT_MAX_BYTES="
            f"{BUDGET['snapshot_max_bytes_per_profile']}") in out
    assert (f"STATE_DB_SNAPSHOT_MIN_FREE_GB="
            f"{BUDGET['snapshot_min_free_gb']}") in out
    assert (f"STATE_DB_SNAPSHOT_KEEP_RECENT="
            f"{BUDGET['snapshot_keep_recent']}") in out
    assert "ExecStart=/usr/bin/python3 %h/.hermes/scripts/state_db_snapshot.py" in out


def test_role_templates_the_unit_and_does_not_copy_it():
    templates = [t for t in TASKS if isinstance(t, dict)
                 and "ansible.builtin.template" in t]
    assert any(str(t["ansible.builtin.template"].get("src", "")).endswith(
        "state-db-snapshot.service.j2") for t in templates), \
        "role 23 must render state-db-snapshot.service.j2"
    # The old copy path must be gone (single source).
    copies = [t for t in TASKS if isinstance(t, dict)
              and "ansible.builtin.copy" in t]
    for t in copies:
        loop = t["ansible.builtin.copy"].get("loop") or []
        assert "state-db-snapshot.service" not in loop
