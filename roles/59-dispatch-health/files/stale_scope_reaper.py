#!/usr/bin/env python3
"""stale_scope_reaper.py — stop wedged hermes-worker-proc_*.scope units.

A worker turn is bounded by `kanban.default_max_runtime_seconds` (~90 min). A
transient `hermes-worker-proc_*.scope` still active well past that is wedged:
its main process is gone but orphaned children keep the scope alive and leak
processes/memory. 2026-10-08 CobradorWave: a scope wedged 1d21h held 20 root
`dhclient` processes (network test with no cleanup).

Bounded, idempotent, no LLM. Writes a JSON result; always exits 0 (a reaper
must not fail its timer). `--dry-run` reports without stopping anything.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BOT = Path.home() / ".hermes" / "bot"
RESULT = BOT / "stale_scope_reaper.json"
CGROUP_ROOT = Path("/sys/fs/cgroup")
# Worker turns are capped at ~90 min; anything active past 3 h is wedged.
MAX_AGE_S = int(os.environ.get("STALE_SCOPE_MAX_AGE_S", "10800"))


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args],
                          capture_output=True, text=True, timeout=30)


def _scopes() -> list[str]:
    r = _systemctl("list-units", "hermes-worker-proc_*.scope", "--all",
                   "--no-legend", "--plain")
    out = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("hermes-worker-proc_"):
            out.append(parts[0])
    return out


def _age_s(unit: str) -> float | None:
    r = _systemctl("show", unit, "-p", "ActiveEnterTimestampMonotonic", "--value")
    try:
        return (time.monotonic()) - (int(r.stdout.strip()) / 1_000_000.0)
    except (ValueError, TypeError):
        return None


def _cgroup_pids(unit: str) -> list[int]:
    r = _systemctl("show", unit, "-p", "ControlGroup", "--value")
    cg = r.stdout.strip()
    if not cg:
        return []
    procs = CGROUP_ROOT / cg.lstrip("/") / "cgroup.procs"
    try:
        return [int(x) for x in procs.read_text().split()]
    except (OSError, ValueError):
        return []


def reap(dry_run: bool = False) -> dict:
    stopped, kept = [], []
    for unit in _scopes():
        age = _age_s(unit)
        if age is None or age <= MAX_AGE_S:
            kept.append(unit)
            continue
        # Capture the cgroup members BEFORE stopping: root-owned orphans
        # (dhclient) can survive the scope stop, so kill them by pid.
        pids = _cgroup_pids(unit)
        if not dry_run:
            _systemctl("stop", unit)
            for pid in pids:
                subprocess.run(["sudo", "-n", "kill", "-9", str(pid)],
                               capture_output=True)
        stopped.append({"unit": unit, "age_s": round(age), "pids": len(pids)})
    out = {
        "ts": time.time(),
        "iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "max_age_s": MAX_AGE_S,
        "dry_run": dry_run,
        "stopped": stopped,
        "active": len(kept),
    }
    try:
        BOT.mkdir(parents=True, exist_ok=True)
        RESULT.write_text(json.dumps(out, indent=2) + "\n")
    except OSError:
        pass
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reap wedged worker scopes")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out = reap(args.dry_run)
    if args.json or args.dry_run:
        print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
