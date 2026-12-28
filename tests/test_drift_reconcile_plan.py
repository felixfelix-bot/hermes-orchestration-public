#!/usr/bin/env python3
"""Tests for the repo_drift_check reconcile plan (card t_a7b71cae).

The auditor reports a STATE per managed file; the reconciler needs an ACTION.
This pins the mapping from state to action, which is the part that was wrong in
docs/REPORT-live-vs-repo-drift-2026-10-08.md: it counted "69 DRIFTED_REPO_NEWER"
without splitting authority=repo rows (a role converge fixes them) from
authority=live rows (a converge must NOT touch them; live is the source of truth
and the repo follows live).

Action buckets
--------------
deploy      authority=repo + DRIFTED_REPO_NEWER  -> converge fast-forwards live
install     authority=repo + MISSING_LIVE        -> repo has it, live does not;
                                                    recoverable direction is
                                                    repo->live (owner_role says
                                                    which role installs it)
commit_back authority=live + (DRIFTED_LIVE_NEWER | MISSING_REPO)
                                                 -> live is genuinely newer /
                                                    not yet mirrored
manual      authority=repo + (DRIFTED_LIVE_NEWER | MISSING_REPO)
                                                 -> live file on a repo-owned
                                                    path the repo does not
                                                    agree with: blocking, never
                                                    auto-reverted or deleted
live_stale  authority=live + (DRIFTED_REPO_NEWER | MISSING_LIVE)
                                                 -> repo mirror ahead of live;
                                                    live is NEVER reverted from
                                                    the repo copy

The map is TOTAL over every (authority, state) pair except IN_SYNC (which is a
no-op by definition), so no audited row can be silently dropped. Rows carrying a
state other than IN_SYNC yet landing in no bucket are surfaced under
plan["unmapped"] and pinned empty by the tests — that is the structural guard
for the defect a cold cross-family review (gpt-6-astra, PR #812) found in the
first cut of this function, where 174 authority=repo MISSING_LIVE rows were
silently absent from every bucket.

Note on `install`: the bucket is the DIRECTION (repo->live), not a promise that
a converge will act. Whether a role actually installs a given path is a separate
manifest-vs-roles question (`owner_role` is carried on the row so the follow-up
can check it); measured on this node only 42 of the 174 basenames are referenced
by any role under roles/, so the other 132 are manifest/repo-only entries the
converge will NOT install. Reporting them as `install` (with the direction made
explicit) is strictly more informative than the first cut, which dropped them.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import repo_drift_check as rdc  # noqa: E402


def _row(repo_path, live_path, authority, state, n=0):
    return {"repo_path": repo_path, "live_path": live_path,
            "authority": authority, "state": state, "rule_id": f"r{n}"}


def _rows():
    return [
        # repo-owned, repo newer -> a converge deploys it
        _row("scripts/fleet/build-offload.sh", "/h/.hermes/scripts/build-offload.sh",
             "repo", rdc.DRIFTED_REPO_NEWER),
        _row("state/fleet/model_tiers.yaml", "/h/.hermes/bot/model_tiers.yaml",
             "repo", rdc.DRIFTED_REPO_NEWER),
        # live-owned, live newer -> belongs in the repo
        _row("state/manager/scripts/zai_monitor.py",
             "/h/.hermes/profiles/manager/scripts/zai_monitor.py",
             "live", rdc.DRIFTED_LIVE_NEWER),
        # live-owned, repo newer -> mirror ahead; NOT a deploy, NOT a revert
        _row("state/manager/skills/devops/nostr-git/SKILL.md",
             "/h/.hermes/profiles/manager/skills/devops/nostr-git/SKILL.md",
             "live", rdc.DRIFTED_REPO_NEWER),
        # repo-owned, live newer -> blocking unmanaged edit, never auto-reverted
        _row("scripts/engine/rate_limit_gate.py", "/h/.hermes/bot/rate_limit_gate.py",
             "repo", rdc.DRIFTED_LIVE_NEWER),
        # in sync -> nothing to do
        _row("scripts/fleet/fleet_root.py", "/h/.hermes/scripts/fleet_root.py",
             "repo", rdc.IN_SYNC),
        _row("state/manager/scripts/disk_offload.py",
             "/h/.hermes/profiles/manager/scripts/disk_offload.py",
             "live", rdc.IN_SYNC),
    ]


def test_reconcile_plan_splits_actions_by_authority():
    plan = rdc.reconcile_plan(_rows())

    assert [r["repo_path"] for r in plan["deploy"]] == [
        "scripts/fleet/build-offload.sh", "state/fleet/model_tiers.yaml"]
    assert [r["repo_path"] for r in plan["commit_back"]] == [
        "state/manager/scripts/zai_monitor.py"]
    assert [r["repo_path"] for r in plan["live_stale"]] == [
        "state/manager/skills/devops/nostr-git/SKILL.md"]
    assert [r["repo_path"] for r in plan["manual"]] == [
        "scripts/engine/rate_limit_gate.py"]


def test_reconcile_plan_counts_match_buckets():
    plan = rdc.reconcile_plan(_rows())
    assert plan["counts"] == {"deploy": 2, "install": 0, "commit_back": 1,
                              "live_stale": 1, "manual": 1}


def test_reconcile_plan_never_deploys_an_authority_live_path():
    plan = rdc.reconcile_plan(_rows())
    assert all(r["authority"] == "repo" for r in plan["deploy"])
    assert all(r["authority"] == "live" for r in plan["commit_back"])


def test_reconcile_plan_is_empty_for_clean_audit():
    plan = rdc.reconcile_plan([])
    assert plan["counts"] == {"deploy": 0, "install": 0, "commit_back": 0,
                              "live_stale": 0, "manual": 0}
    for k in ("deploy", "install", "commit_back", "live_stale", "manual"):
        assert plan[k] == []
    assert plan["unmapped"] == []


def test_reconcile_plan_buckets_missing_live_as_install():
    """A repo-owned file absent from live is repo->live work, not nothing.

    The first cut of this function DROPPED this row, which is exactly the defect
    a cold cross-family review found (gpt-6-astra, PR #812): 174 such rows on
    this node were missing from every bucket while the report read as complete.
    """
    rows = [_row("scripts/fleet/x.sh", "/h/.hermes/scripts/x.sh", "repo",
                 rdc.MISSING_LIVE)]
    plan = rdc.reconcile_plan(rows)
    assert [r["repo_path"] for r in plan["install"]] == ["scripts/fleet/x.sh"]
    assert plan["unmapped"] == []
    assert plan["counts"] == {"deploy": 0, "install": 1, "commit_back": 0,
                              "live_stale": 0, "manual": 0}


def test_reconcile_plan_never_deletes_or_reverts_an_authority_live_path():
    """authority=live rows are only ever commit_back / live_stale — never a
    deploy (that would revert live from the repo) and never manual (that would
    make a live-authored path blocking)."""
    rows = [_row("state/manager/skills/x/SKILL.md", "/h/.hermes/p/x/SKILL.md",
                 "live", s, i) for i, s in enumerate(
        (rdc.MISSING_LIVE, rdc.MISSING_REPO, rdc.DRIFTED_REPO_NEWER,
         rdc.DRIFTED_LIVE_NEWER))]
    plan = rdc.reconcile_plan(rows)
    assert plan["deploy"] == [] and plan["install"] == [] and plan["manual"] == []
    assert len(plan["commit_back"]) == 2 and len(plan["live_stale"]) == 2
