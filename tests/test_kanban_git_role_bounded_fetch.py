#!/usr/bin/env python3
"""Role 51 must bound its align `git fetch`.

2026-10-06: the shared kanban repo held ~17M git objects; the unbounded
`git fetch origin` in the "Align a fresh kanban repo" task stalled the role-51
deploy. Guard that the fetch is wrapped in `timeout`.
"""
from __future__ import annotations

from pathlib import Path

ROLE = (Path(__file__).resolve().parent.parent
        / "roles" / "51-kanban-git" / "tasks" / "main.yml")
DEFAULTS = (Path(__file__).resolve().parent.parent
            / "roles" / "51-kanban-git" / "defaults" / "main.yml")


def test_align_fetch_is_bounded():
    lines = ROLE.read_text().splitlines()
    fetch_lines = [ln for ln in lines if "fetch origin" in ln]
    assert fetch_lines, "no `fetch origin` line found in role 51"
    for line in fetch_lines:
        assert "timeout" in line, f"unbounded fetch: {line.strip()}"


def test_fetch_timeout_default_exists():
    text = DEFAULTS.read_text()
    assert "kanban_git_fetch_timeout" in text
