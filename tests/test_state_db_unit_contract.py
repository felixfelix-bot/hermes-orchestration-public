#!/usr/bin/env python3
"""Contract between the state-db-snapshot systemd unit and its script.

2026-10-07: commit 0b234a3d added ``STATE_DB_SNAPSHOT_MAX_BYTES`` /
``MIN_FREE_GB`` to the unit, but the script deployed from ``scripts/fleet`` was
the STALE pre-fix copy that ignores them — so the byte cap was configured but
INERT. This test fails closed on that class: every ``Environment=`` key the unit
sets must be read by the script it runs.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The unit is a Jinja template now: the byte cap and free-space headroom are
# rendered from role defaults (<- state/fleet/disk_budget.json), so the values
# cannot drift from the script's knobs.
UNIT = ROOT / "systemd" / "state-db-snapshot.service.j2"
SCRIPT = ROOT / "scripts" / "fleet" / "state_db_snapshot.py"


def _unit_env_names(text: str) -> list[str]:
    names: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line.startswith("Environment="):
            continue
        assign = line[len("Environment="):]
        if "=" in assign:
            name = assign.split("=", 1)[0].strip()
            # Only the job's own tuning knobs are a contract; PATH/HOME are
            # process plumbing every unit needs.
            if name.startswith("STATE_DB_"):
                names.append(name)
    return names


def test_unit_and_script_exist():
    assert UNIT.is_file(), "state-db-snapshot.service.j2 missing"
    assert SCRIPT.is_file(), "state_db_snapshot.py missing"
    # Single source: the plain hardcoded unit must be gone (it silently drifted
    # from the script — the 0b234a3d gap this repo is fixing).
    assert not (ROOT / "systemd" / "state-db-snapshot.service").exists(), \
        "a hardcoded state-db-snapshot.service reappeared; render the .j2 instead"


def test_every_unit_env_key_is_read_by_the_script():
    env = _unit_env_names(UNIT.read_text())
    src = SCRIPT.read_text()
    assert env, "unit pins no retention environment — unexpected"
    inert = [k for k in env if k not in src]
    assert not inert, (
        f"unit sets environment the script never reads (inert config): {inert}. "
        "The script deployed from scripts/fleet must be the fixed version."
    )


def test_byte_cap_and_min_free_are_declared_and_consumed():
    unit = UNIT.read_text()
    src = SCRIPT.read_text()
    for key in ("STATE_DB_SNAPSHOT_MAX_BYTES", "STATE_DB_SNAPSHOT_MIN_FREE_GB"):
        assert key in unit, f"{key} missing from the unit"
        assert key in src, f"{key} not read by the snapshot script"
