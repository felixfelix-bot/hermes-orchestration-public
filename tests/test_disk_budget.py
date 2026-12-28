#!/usr/bin/env python3
"""Invariant: the snapshot disk budget is config-as-code, in exactly one shape.

`state/fleet/disk_budget.json` is the declared budget. Role 23's defaults mirror
it and are rendered into the systemd unit. This test fails if the JSON, the role
defaults, or the unit template drift apart — the failure mode that let a
count-only retention silently fill the disk (2026-10-07).
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
BUDGET = json.loads((ROOT / "state" / "fleet" / "disk_budget.json").read_text())
DEFAULTS = yaml.safe_load((ROOT / "roles" / "23-state-health"
                           / "defaults" / "main.yml").read_text())
UNIT = (ROOT / "systemd" / "state-db-snapshot.service.j2").read_text()

# budget key -> role default variable that must carry the same value
MIRROR = {
    "snapshot_max_bytes_per_profile": "state_db_snapshot_max_bytes",
    "snapshot_min_free_gb": "state_db_snapshot_min_free_gb",
    "snapshot_keep_recent": "state_db_snapshot_keep_recent",
    "snapshot_daily_keep": "state_db_snapshot_daily_keep",
    "snapshot_corpus_max_bytes": "state_db_snapshot_corpus_max_bytes",
    "snapshot_skip_idle": "state_db_snapshot_skip_idle",
}

# unit env key -> role default variable it must interpolate
WIRED = {
    "STATE_DB_SNAPSHOT_MAX_BYTES": "state_db_snapshot_max_bytes",
    "STATE_DB_SNAPSHOT_MIN_FREE_GB": "state_db_snapshot_min_free_gb",
    "STATE_DB_SNAPSHOT_KEEP_RECENT": "state_db_snapshot_keep_recent",
    "STATE_DB_SNAPSHOT_DAILY_KEEP": "state_db_snapshot_daily_keep",
    "STATE_DB_SNAPSHOT_SKIP_IDLE": "state_db_snapshot_skip_idle",
}


def test_budget_is_sane():
    assert BUDGET["snapshot_max_bytes_per_profile"] > 0
    assert BUDGET["snapshot_min_free_gb"] > 0
    assert BUDGET["snapshot_keep_recent"] >= 1
    assert BUDGET["snapshot_daily_keep"] >= 1
    # The corpus bound must at least admit one profile's cap.
    assert (BUDGET["snapshot_corpus_max_bytes"]
            >= BUDGET["snapshot_max_bytes_per_profile"])


def test_role_defaults_mirror_the_budget_json():
    for key, var in MIRROR.items():
        assert var in DEFAULTS, f"role default {var} missing"
        assert DEFAULTS[var] == BUDGET[key], (
            f"{var}={DEFAULTS[var]} != budget {key}={BUDGET[key]}; "
            "state/fleet/disk_budget.json is the single source"
        )


def test_unit_template_interpolates_the_budget_vars():
    for env_key, var in WIRED.items():
        assert env_key in UNIT, f"{env_key} missing from the unit template"
        assert var in UNIT, (
            f"{env_key} does not interpolate {var}; the unit must render from "
            "role defaults, not hardcode a literal"
        )
