#!/usr/bin/env python3
"""Contract between role 23 defaults and the state-db timer templates.

2026-10-09: the declared interval knobs (state_db_guard_interval_s /
state_db_snapshot_interval_s) were DEAD config — the timers were static files
with a hardcoded OnUnitActiveSec=900, so changing the defaults changed nothing
(https://github.com/example-user/hermes-orchestration kanban t_7870ceb8).
The timers are now Jinja templates like state-db-snapshot.service.j2; this test
fails if the templates stop rendering the declared cadence.
"""
from __future__ import annotations

from pathlib import Path

import yaml
from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = yaml.safe_load((ROOT / "roles" / "23-state-health"
                           / "defaults" / "main.yml").read_text())


def _render(name: str) -> str:
    src = (ROOT / "systemd" / name).read_text()
    env = Environment(undefined=StrictUndefined, keep_trailing_newline=True)
    return env.from_string(src).render(**DEFAULTS)


def test_static_timer_files_are_gone():
    # Single source: the hardcoded timers must not come back.
    assert not (ROOT / "systemd" / "state-db-guard.timer").exists(), \
        "static state-db-guard.timer reappeared; render the .j2 instead"
    assert not (ROOT / "systemd" / "state-db-snapshot.timer").exists(), \
        "static state-db-snapshot.timer reappeared; render the .j2 instead"


def test_guard_timer_renders_declared_interval():
    out = _render("state-db-guard.timer.j2")
    assert "{{" not in out and "}}" not in out, "unresolved Jinja in guard timer"
    assert (f"OnUnitActiveSec={DEFAULTS['state_db_guard_interval_s']}" in out), \
        "guard timer does not carry state_db_guard_interval_s"


def test_snapshot_timer_renders_declared_interval():
    out = _render("state-db-snapshot.timer.j2")
    assert "{{" not in out and "}}" not in out, "unresolved Jinja in snapshot timer"
    assert (f"OnUnitActiveSec={DEFAULTS['state_db_snapshot_interval_s']}" in out), \
        "snapshot timer does not carry state_db_snapshot_interval_s"


def test_snapshot_timer_slower_than_guard():
    # The guard's state file IS a liveness signal (TIMER_STALE_S=1800 in
    # fleet_component_health.probe_timers); the snapshot's is not. Recovery
    # point for the snapshot path is hourly, not every 15 min — on the 7 GB
    # CobradorWave node a 15-min 1.2 GB backup copy was ~115 GB/day of writes
    # and a ~1 GB memory peak twice per hour (t_7870ceb8).
    assert DEFAULTS["state_db_snapshot_interval_s"] >= 3600
