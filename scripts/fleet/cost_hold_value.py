#!/usr/bin/env python3
"""cost_hold_value.py — resolve the effective cron.max_parallel_jobs.

Reads state/fleet/cost_hold.json (the single source of truth) and prints the
effective concurrency cap for the base config:

  * hold active  -> policy["max_parallel_jobs"]      (default 1)
  * hold expired -> policy["base_max_parallel_jobs"] (default 2)
  * disabled     -> base value

Pure and clock-injectable so it is unit-testable and cron/ansible safe.

Usage:
  cost_hold_value.py <policy.json> [--now 2026-09-24T05:00:00Z]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path


def _parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def hold_active(policy: dict, now: datetime | None = None) -> bool:
    """True when the hold is enabled and not yet past its deadline."""
    if not policy.get("enabled", False):
        return False
    until = _parse_iso(str(policy.get("until", "")))
    if until is None:
        # An enabled hold with no/invalid deadline stays on (fail-safe: keep
        # costs down rather than silently lifting the cap).
        return True
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now < until


def effective_max_parallel_jobs(policy: dict, now: datetime | None = None) -> int:
    if hold_active(policy, now):
        return int(policy.get("max_parallel_jobs", 1))
    return int(policy.get("base_max_parallel_jobs", 2))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("policy", help="path to cost_hold.json")
    ap.add_argument("--now", default=None,
                    help="override clock (ISO8601) for testing/preview")
    args = ap.parse_args(argv)
    policy = json.loads(Path(args.policy).read_text(encoding="utf-8"))
    now = _parse_iso(args.now) if args.now else None
    print(effective_max_parallel_jobs(policy, now))
    return 0


if __name__ == "__main__":
    sys.exit(main())
