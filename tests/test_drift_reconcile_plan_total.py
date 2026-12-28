#!/usr/bin/env python3
"""Totality guard for reconcile_plan (card t_a7b71cae, review finding F1).

A cold cross-family review (gpt-6-astra, PR #812) found that the first cut of
``reconcile_plan`` silently dropped every authority=repo MISSING_LIVE row: 174 of
them on this node were in NO bucket, so the report claimed the reconcile was
complete while 174 repo-owned files were absent from live and unmentioned.

These tests pin the invariant the fix has to satisfy: for EVERY state the auditor
can emit except IN_SYNC, every authority gets exactly one action. Nothing that
the auditor bothered to report may vanish from the plan.
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import repo_drift_check as rdc  # noqa: E402

ALL_STATES = (rdc.IN_SYNC, rdc.MISSING_LIVE, rdc.MISSING_REPO,
              rdc.DRIFTED_REPO_NEWER, rdc.DRIFTED_LIVE_NEWER)
ACTIONABLE = tuple(s for s in ALL_STATES if s != rdc.IN_SYNC)


def _row(authority, state, n=0):
    return {"repo_path": f"repo/f{n}.sh", "live_path": f"/h/.hermes/f{n}.sh",
            "authority": authority, "state": state, "rule_id": "r"}


def _bucketed(plan):
    """Every row placed in any action bucket, in bucket order."""
    out = []
    for a in rdc.RECONCILE_ACTIONS:
        out.extend(r["repo_path"] for r in plan[a])
    return out


def test_every_actionable_state_authority_pair_maps_to_an_action():
    """No (authority, state) pair the auditor can emit is silently dropped."""
    missing = []
    for authority, state in itertools.product(("repo", "live"), ACTIONABLE):
        plan = rdc.reconcile_plan([_row(authority, state)])
        if not _bucketed(plan):
            missing.append((authority, state))
    assert missing == [], f"(authority, state) pairs with no action: {missing}"


def test_unmapped_bucket_is_empty_for_all_actionable_pairs():
    for authority, state in itertools.product(("repo", "live"), ACTIONABLE):
        plan = rdc.reconcile_plan([_row(authority, state)])
        assert plan["unmapped"] == [], (authority, state)


def test_in_sync_rows_are_the_only_thing_not_bucketed():
    rows = [_row("repo", s, i) for i, s in enumerate(ALL_STATES)]
    rows += [_row("live", s, i + 10) for i, s in enumerate(ALL_STATES)]
    plan = rdc.reconcile_plan(rows)
    assert len(_bucketed(plan)) == 2 * len(ACTIONABLE)
    assert plan["unmapped"] == []
