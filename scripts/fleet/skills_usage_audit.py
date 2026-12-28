#!/usr/bin/env python3
"""Audit skills by usage: never-used / stale archive candidates.

Reads the skills `.usage.json` (per-skill last_used_at / last_viewed_at /
created_at) that hermes writes next to the skills tree. Thresholds mirror the
curator config (stale_after_days=30, archive_after_days=90). This script only
REPORTS — archiving stays a curator/human action.

Usage:
  python3 scripts/fleet/skills_usage_audit.py \
      --usage ~/.hermes/profiles/manager/skills/.usage.json \
      [--stale-days 30] [--archive-days 90] [--json]
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path


def _parse(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def audit(usage: dict, now: datetime, stale_days: float, archive_days: float) -> dict:
    never_used, stale, archive, total = [], [], [], 0
    for name, rec in usage.items():
        if not isinstance(rec, dict):
            continue
        total += 1
        if rec.get("archived_at"):
            continue
        used = _parse(rec.get("last_used_at")) or _parse(rec.get("last_viewed_at"))
        created = _parse(rec.get("created_at"))
        ref = used or created
        if used is None:
            never_used.append(name)
        if ref is None:
            continue
        age_days = (now - ref).total_seconds() / 86400.0
        if age_days > archive_days:
            archive.append((name, round(age_days, 1)))
        elif age_days > stale_days:
            stale.append((name, round(age_days, 1)))
    return {
        "total": total,
        "never_used": sorted(never_used),
        "stale_gt_days": sorted(stale, key=lambda x: -x[1]),
        "archive_candidates_gt_days": sorted(archive, key=lambda x: -x[1]),
        "stale_days": stale_days,
        "archive_days": archive_days,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--usage", required=True)
    ap.add_argument("--stale-days", type=float, default=30.0)
    ap.add_argument("--archive-days", type=float, default=90.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    usage = json.loads(Path(a.usage).expanduser().read_text())
    rep = audit(usage, datetime.now(timezone.utc), a.stale_days, a.archive_days)
    if a.json:
        print(json.dumps(rep, indent=2))
        return 0
    print(f"skills tracked: {rep['total']}")
    print(f"never used: {len(rep['never_used'])}")
    print(f"stale  >{a.stale_days:.0f}d: {len(rep['stale_gt_days'])}")
    print(f"archive >{a.archive_days:.0f}d: {len(rep['archive_candidates_gt_days'])}")
    print("\narchive candidates (oldest first):")
    for name, age in rep["archive_candidates_gt_days"][:25]:
        print(f"  {age:8.1f}d  {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
