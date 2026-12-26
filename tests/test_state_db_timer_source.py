#!/usr/bin/env python3
"""Role 23 must render the state-db timers from the repo, not the live dir.

2026-10-09 (t_7870ceb8 follow-up): the first cut copied the .timer.j2 sources
into ~/.config/systemd/user and then rendered FROM that live path. In
`ansible --check` the copy does not place files, so the template task failed
("Could not find or access .../state-db-guard.timer.j2") and deploy.sh's
check-first gate refused the converge. The sibling state-db-snapshot.service
render sources {{ repo_dir }}/systemd/... directly; the timers must too.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS = yaml.safe_load((ROOT / "roles" / "23-state-health"
                        / "tasks" / "main.yml").read_text())


def _find(name_prefix: str) -> dict:
    for task in TASKS:
        if isinstance(task, dict) and task.get("name", "").startswith(name_prefix):
            return task
    raise AssertionError(f"task '{name_prefix}...' not found in role 23")


def test_timer_render_sources_repo_dir():
    task = _find("Render the state.db timers from the declared cadence")
    src = task["ansible.builtin.template"]["src"]
    assert "repo_dir" in src and "ansible_user_dir" not in src, (
        f"timer render must source .j2 from {{{{ repo_dir }}}} (check-mode "
        f"safe, single source of truth), got: {src!r}"
    )
    assert src.endswith(".j2"), f"render src must be a template, got: {src!r}"
    loop = task.get("loop") or []
    assert sorted(loop) == ["state-db-guard.timer", "state-db-snapshot.timer"], (
        f"timer render loop must name both timers, got: {loop!r}"
    )


def test_copy_loop_does_not_ship_j2_sources():
    task = _find("Install the self-heal systemd user units")
    loop = task.get("loop") or []
    j2 = [item for item in loop if str(item).endswith(".j2")]
    assert not j2, (
        "role 23 must not copy raw .j2 sources into the live systemd dir "
        f"(they are rendered, not shipped): found {j2}"
    )
