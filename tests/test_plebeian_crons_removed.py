#!/usr/bin/env python3
"""Plebeian cron removal (2026-10-16, operator request).

Remove the plebeian-SPECIFIC crons (wasted resources) while KEEPING the two that
drive the generic review loop (balloon/proteomics spatial reviews, which read
review_targets.json): `plebeian-review-detector` + `plebeian-review-enqueue`.
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DESIRED = REPO / "config" / "desired" / "cron" / "jobs.desired.json"

KEEP = {"plebeian-review-detector", "plebeian-review-enqueue"}
# The 11 removed plebeian-specific crons.
REMOVED = {
    "plebeian-relay-action-router", "plebeian-unblock-route",
    "plebeian-pr-review-autodispatch", "plebeian-backlog-actionable-digest",
    "plebeian-slot-watch", "plebeian-unblock-scanner", "plebeian-pr-monitor",
    "plebeian-catchup-sweep", "plebeian-dleq-impl-to-PR",
    "plebeian-pr-approval-watcher", "plebeian-own-pr-fix-dispatch",
}


def _names() -> set[str]:
    d = json.loads(DESIRED.read_text())
    return {(v.get("name") or "") for v in d["jobs"].values()}


def test_removed_plebeian_crons_are_gone_from_desired():
    names = _names()
    still = sorted(REMOVED & names)
    assert not still, f"plebeian-specific crons still in config-as-code: {still}"


def test_generic_review_loop_crons_are_kept():
    names = _names()
    for k in KEEP:
        assert k in names, f"{k} must be KEPT (drives balloon/proteomics reviews)"


def test_no_new_plebeian_crons_beyond_the_kept_two():
    plebeian = {n for n in _names() if "plebeian" in n.lower()}
    assert plebeian == KEEP, f"unexpected plebeian crons: {plebeian - KEEP}"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
