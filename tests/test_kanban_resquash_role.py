#!/usr/bin/env python3
"""Role 51 must expose the opt-in, tagged `kanban-resquash` phases.

Phase C (history squash) drives quiesce/verify/resync/resume per node via these
tasks. Guard that all four are tagged and var-gated so a normal playbook run is
unaffected.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "roles" / "51-kanban-git" / "tasks" / "main.yml"
DEFAULTS = ROOT / "roles" / "51-kanban-git" / "defaults" / "main.yml"

PHASES = [
    "kanban_resquash_quiesce",
    "kanban_resquash_verify",
    "kanban_resquash_reset",
    "kanban_resquash_resume",
]


def test_all_phases_are_guarded_and_tagged():
    text = TASKS.read_text()
    assert text.count("tags: [kanban-resquash]") >= 4
    for var in PHASES:
        assert var in text, var


def test_phase_vars_default_off():
    defaults = DEFAULTS.read_text()
    for var in PHASES:
        assert f"{var}: false" in defaults, var
