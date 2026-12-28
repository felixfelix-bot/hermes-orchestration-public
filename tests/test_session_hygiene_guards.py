#!/usr/bin/env python3
"""Static guards for session-hygiene.sh: no dead guards, correct reap SQL.

Two failure modes made the 2026-10-07 disk-full event possible and silent:

  * a guard flag assigned but never read (``MGR_UP_SAFE`` was set for the manager
    with a comment, but nothing consulted it);
  * a reap ``UPDATE`` that referenced a table alias (``s.id``/``s.started_at``)
    — an UPDATE has no alias, so it raised ``no such column: s.id`` on every run.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "state" / "manager" / "scripts" / "session-hygiene.sh"
TEXT = SCRIPT.read_text()

_ASSIGN = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=.*$", re.M)


def _assigned_names() -> set[str]:
    return {m.group(1) for m in _ASSIGN.finditer(TEXT)}


def test_no_assigned_variable_is_never_read():
    """Every top-level NAME= assignment must be referenced again.

    This is the generic form of the dead guard: a variable written once and
    never used (the ``MGR_UP_SAFE`` bug) cannot influence any branch.
    """
    dead = []
    for name in sorted(_assigned_names()):
        refs = len(re.findall(rf"\b{re.escape(name)}\b", TEXT))
        if refs <= 1:
            dead.append(name)
    assert not dead, f"assigned but never read (dead guard): {dead}"


def test_manager_profile_is_in_the_loop():
    assert re.search(r'"\$PROFILE_ROOT"/manager/', TEXT), \
        "the manager profile must be in the hygiene loop (it was skipped before)"


def test_reap_sql_has_no_table_alias():
    # The UPDATE must qualify the table by name, not by an alias. An alias is a
    # token between ``sessions`` and the following SQL clause keyword.
    assert not re.search(
        r"\bFROM\s+sessions\s+[A-Za-z_][A-Za-z0-9_]*\s+"
        r"(?:WHERE|SET|ORDER\s+BY|GROUP\s+BY|LIMIT|HAVING)\b", TEXT), \
        "reap SQL uses a table alias; an UPDATE has no alias"
    assert "m.session_id=sessions.id" in TEXT
    assert "sessions.started_at" in TEXT
    assert "UPDATE sessions SET ended_at" in TEXT


def test_manager_guard_is_actually_consulted():
    # The exemption must gate the skip, not merely be set.
    assert re.search(r'MGR_UP_SAFE"\s*!=\s*"1"', TEXT), \
        "MGR_UP_SAFE is set but never consulted in a guard condition"
