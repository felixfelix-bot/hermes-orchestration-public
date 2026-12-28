#!/usr/bin/env python3
"""cron_expiry.py — disable cron jobs past their expiry (reversible).

Jobs pile up and keep doing work that is no longer required. This governor
disables (never deletes) an enabled job once it is past its expiry, so it stops
consuming slots/tokens until someone renews it.

Expiry sources (config-as-code, either):
  * the job's own ``expires_at`` field (ISO date/datetime), or
  * ``state/fleet/cron_expiries.json`` = {"<job name>": "<ISO date>"}

Renewal = remove the date / update it (or re-enable). Reversible.

Usage: cron_expiry.py [--apply] [--expiries PATH] [--now ISO]

Fail-closed contract (same as cron_agent_guard.py): a missing or unreadable job
store prints a message NAMING the path and the store that was not audited, changes
nothing, and exits 0. This script is the first ExecStart= of
systemd/cron-governance.service, so raising here would also suppress the
agent-guard line and make the unit's failure output ambiguous.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import os

# The cron store of the owning home — same resolution cron/scheduler.py uses
# for script paths ($HERMES_HOME as set by the gateway unit / ensure_cron.py,
# else the real ~/.hermes). A hard-coded profiles/manager store is dead on
# every default-home host (t_e2f5577b): expiry would audit nothing while the
# cron-governance timer reported success.
HERMES = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
JOBS = HERMES / "cron" / "jobs.json"
DEFAULT_EXPIRIES = Path(__file__).resolve().parent.parent.parent / "state" / "fleet" / "cron_expiries.json"


def _parse(ts) -> float | None:
    if not ts:
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    s = str(ts).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s, "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def expired(jobs: list[dict], expiries: dict, now: float) -> list[str]:
    """Names of enabled jobs whose expiry is in the past."""
    out = []
    for j in jobs:
        name = j.get("name") or ""
        if not j.get("enabled", True):
            continue
        ts = _parse(j.get("expires_at")) or _parse(expiries.get(name))
        if ts is not None and ts < now:
            out.append(name)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--expiries", default=str(DEFAULT_EXPIRIES))
    ap.add_argument("--jobs", default=str(JOBS))
    ap.add_argument("--now", default="")
    args = ap.parse_args()

    now = _parse(args.now) or time.time()
    try:
        expiries = json.loads(Path(args.expiries).read_text())
        if not isinstance(expiries, dict):
            expiries = {}
    except Exception:
        expiries = {}

    jp = Path(args.jobs)
    if not jp.exists():
        # Same fail-closed contract as cron_agent_guard.py — and for the same
        # reason: a missing store must be NAMED, not tracebacked. This script is
        # the FIRST ExecStart= of systemd/cron-governance.service, so the old
        # behaviour (uncaught FileNotFoundError, rc=1) also aborted the unit
        # before the agent-guard line could run or report.
        print(f"cron-expiry: jobs file not found at {jp} "
              f"(default should resolve to {JOBS}) — no action; "
              f"store not audited: {args.jobs}", file=sys.stderr)
        return 0
    try:
        data = json.loads(jp.read_text())
    except Exception as e:
        # A malformed store is the same drift class: name it, change nothing.
        print(f"cron-expiry: cannot read jobs file {jp} ({e}) — no action; "
              f"store not audited: {args.jobs}", file=sys.stderr)
        return 0
    wrapper = data if isinstance(data, dict) and isinstance(data.get("jobs"), list) else None
    jobs = data["jobs"] if wrapper is not None else data

    names = expired(jobs, expiries, now)
    if not names:
        print("cron-expiry: no expired jobs")
        return 0
    if not args.apply:
        print(f"cron-expiry: {len(names)} expired job(s) (report-only):")
        for n in names:
            print(f"  - {n}")
        return 0

    bak = jp.with_suffix(jp.suffix + f".bak-expiry-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        shutil.copy2(jp, bak)
    except OSError as e:
        # Same contract as the store read above: name the failure and change
        # nothing. Non-zero because --apply was asked to act and could not; a
        # silent 0 here would report a renewed fleet that never happened.
        print(f"cron-expiry: cannot back up {jp} to {bak} ({e}) — no action; "
              f"store NOT modified: {args.jobs}", file=sys.stderr)
        return 1
    n = 0
    for j in jobs:
        if (j.get("name") or "") in names and j.get("enabled", True):
            j["enabled"] = False
            j["paused"] = True
            j["paused_reason"] = "expired (cron_expiry); renew by clearing expires_at / re-enabling"
            n += 1
    if wrapper is not None:
        wrapper["jobs"] = jobs
        wrapper["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        jp.write_text(json.dumps(wrapper, indent=2) + "\n")
    else:
        jp.write_text(json.dumps(jobs, indent=2) + "\n")
    print(f"cron-expiry: disabled {n} expired job(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
