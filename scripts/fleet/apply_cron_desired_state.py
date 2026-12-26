#!/usr/bin/env python3
"""apply_cron_desired_state.py — converge cron jobs to a tracked desired state.

Reads state/fleet/cron_desired_state.json and, for every listed job id, ensures
the job's ``enabled`` / ``schedule`` / ``script`` / ``no_agent`` / ``deliver`` fields match.
Edits jobs.json directly (the same file the cron CLI writes), so it is
idempotent and testable without a running gateway. Jobs not listed are left
untouched; a job listed but absent is reported, not created.

Usage:
  apply_cron_desired_state.py --desired <desired.json> --jobs <jobs.json>
                              [--dry-run | --check [--report-only]]
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path


def _norm_schedule(value):
    """Normalise a cron expression into the job's schedule dict shape."""
    if isinstance(value, str):
        return {"kind": "cron", "expr": value, "display": value}
    return value


def apply_desired(desired: dict, jobs_data: dict) -> list[dict]:
    """Mutate jobs_data in place; return a list of change records."""
    jobs = jobs_data.get("jobs", jobs_data) if isinstance(jobs_data, dict) else jobs_data
    by_id = {j.get("id"): j for j in jobs if isinstance(j, dict)}
    changes = []
    for jid, want in (desired.get("jobs") or {}).items():
        job = by_id.get(jid)
        if job is None:
            changes.append({"id": jid, "name": want.get("name"), "action": "missing"})
            continue
        diff = {}
        if "enabled" in want and bool(job.get("enabled", True)) != bool(want["enabled"]):
            job["enabled"] = bool(want["enabled"])
            diff["enabled"] = want["enabled"]
        if "no_agent" in want and bool(job.get("no_agent", False)) != bool(want["no_agent"]):
            job["no_agent"] = bool(want["no_agent"])
            diff["no_agent"] = want["no_agent"]
        if "script" in want and job.get("script") != want["script"]:
            job["script"] = want["script"]
            diff["script"] = want["script"]
        if "deliver" in want and job.get("deliver") != want["deliver"]:
            job["deliver"] = want["deliver"]
            diff["deliver"] = want["deliver"]
        # 2026-10-30: a job whose stored origin targets an unconfigured platform
        # (kalman-retune -> matrix) fails delivery even with deliver=local. Null
        # clears the stale origin so delivery falls back to `deliver`.
        if "origin" in want and job.get("origin") != want["origin"]:
            job["origin"] = want["origin"]
            diff["origin"] = want["origin"]
        if "schedule" in want:
            sched = _norm_schedule(want["schedule"])
            if job.get("schedule") != sched:
                job["schedule"] = sched
                diff["schedule"] = want["schedule"]
        if diff:
            changes.append({"id": jid, "name": job.get("name"), "action": "update", "diff": diff})
    return changes


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--desired", required=True)
    ap.add_argument("--jobs", required=True)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true",
                    help="report drift without writing; exit 1 when drift exists")
    ap.add_argument("--report-only", action="store_true",
                    help="with --check: always exit 0 (journal/report use)")
    args = ap.parse_args(argv)

    desired = json.loads(Path(args.desired).read_text(encoding="utf-8"))
    jobs_path = Path(args.jobs)
    jobs_data = json.loads(jobs_path.read_text())
    if args.check:
        jobs_data = copy.deepcopy(jobs_data)

    changes = apply_desired(desired, jobs_data)
    updates = [c for c in changes if c["action"] == "update"]
    missing = [c for c in changes if c["action"] == "missing"]
    for c in missing:
        print(f"[cron-desired] {c['id']} ({c['name']}) not present; skipped")
    for c in updates:
        print(f"[cron-desired] {c['id']} ({c['name']}): {c['diff']}")

    if args.check:
        print(f"[cron-desired] check: {'drift' if updates else 'converged'}"
              f" ({len(updates)} change(s), {len(missing)} missing)")
        if updates and not args.report_only:
            return 1
        return 0

    if updates and not args.dry_run:
        jobs_path.write_text(json.dumps(jobs_data, indent=2) + "\n")
        print(f"[cron-desired] applied {len(updates)} change(s)")
    elif not updates:
        print("[cron-desired] converged; no changes")
    else:
        print(f"[cron-desired] dry-run: {len(updates)} change(s) not written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
