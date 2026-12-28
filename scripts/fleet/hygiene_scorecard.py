#!/usr/bin/env python3
"""hygiene_scorecard.py — weekly fleet-hygiene roll-up (report only).

One small, journalable summary so a week of hygiene trends is visible without
reading six separate reports. It aggregates what the Phase 0–4 tools already
produce, read-only and cheap:

  * disk   — free space on $HOME and worktree footprint vs disk_budget.json
  * worktrees — entry count under ~/worktrees (audit detail stays in
                worktree_orphan_audit.py; this is the trend line)
  * branches — local branches vs merged-into-origin/master
  * drift  — repo_drift_state.json new drift + the last auto-converge stamp
  * cron   — enabled jobs whose last run failed / failed delivery
  * timers — configured hygiene timers that are not enabled (best effort)

Exit 0 always: this is a report, not a gate. Missing inputs are recorded as
null rather than failing the run.

Usage:
  hygiene_scorecard.py [--home PATH] [--repo PATH] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FAILED = {"error", "delivery_failed", "failed"}


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _git(repo: Path, *args: str, timeout: int = 30) -> str:
    try:
        r = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def cron_health(jobs_path: Path) -> dict:
    data = _read_json(jobs_path) or {}
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    jobs = jobs or []
    enabled = [j for j in jobs if j.get("enabled")]
    failing = [j for j in enabled if (j.get("last_status") or "") in FAILED]
    paused_conflict = [j for j in jobs
                       if j.get("enabled") and j.get("state") == "paused"]
    return {"jobs": len(jobs), "enabled": len(enabled),
            "failing": len(failing),
            "failing_names": sorted(j.get("name") or j.get("id")
                                    for j in failing)[:20],
            "enabled_but_paused": len(paused_conflict)}


def branch_health(repo: Path) -> dict:
    local = [b for b in _git(repo, "for-each-ref", "--format=%(refname:short)",
                             "refs/heads").splitlines() if b]
    merged = [b for b in _git(repo, "branch", "--merged",
                              "origin/master", "--format=%(refname:short)"
                              ).splitlines() if b]
    return {"local": len(local), "merged": len(merged),
            "unmerged": max(0, len(local) - len(merged))}


def worktree_health(home: Path, budget_path: Path) -> dict:
    wt = home / "worktrees"
    try:
        entries = sum(1 for _ in os.scandir(wt))
    except OSError:
        entries = 0
    budget = _read_json(budget_path) or {}
    return {"entries": entries,
            "max_gb": budget.get("worktrees_max_gb"),
            "orphan_max_age_days": budget.get("orphan_max_age_days")}


def disk_health(home: Path) -> dict:
    try:
        u = shutil.disk_usage(home)
    except OSError:
        return {"free_gb": None, "used_pct": None}
    return {"free_gb": round(u.free / 1e9, 1),
            "used_pct": round(100 * u.used / u.total, 1)}


def drift_health(state_path: Path, stamp_path: Path) -> dict:
    state = _read_json(state_path) or {}
    stamp = _read_json(stamp_path) or {}
    drifted = state.get("drifted") or []
    return {"drifted": len(drifted) if isinstance(drifted, list) else None,
            "checked_at": state.get("checked_at"),
            "converge_stamp": stamp.get("sig"),
            "converge_ts": stamp.get("ts")}


def timers_health(units: list[str]) -> dict:
    not_enabled = []
    for u in units:
        try:
            r = subprocess.run(["systemctl", "--user", "is-enabled", u],
                               capture_output=True, text=True, timeout=10)
            if r.stdout.strip() != "enabled":
                not_enabled.append(u)
        except (OSError, subprocess.TimeoutExpired):
            not_enabled.append(u)
    return {"checked": len(units), "not_enabled": not_enabled}


HYGIENE_TIMERS = [
    "hermes-state-merge.timer",
    "repo-drift-converge.timer",
    "worktree-orphan-audit.timer",
    "local-branch-reaper.timer",
    "cron-drift-check.timer",
]


def collect(home: Path, repo: Path) -> dict:
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "disk": disk_health(home),
        "worktrees": worktree_health(home, repo / "state/fleet/disk_budget.json"),
        "branches": branch_health(repo),
        "drift": drift_health(home / ".hermes/bot/repo_drift_state.json",
                              home / ".hermes/bot/repo_drift_converge_stamp.json"),
        "cron": cron_health(home / ".hermes/profiles/manager/cron/jobs.json"),
        "timers": timers_health(HYGIENE_TIMERS),
    }


def render(sc: dict) -> str:
    d, w, b = sc["disk"], sc["worktrees"], sc["branches"]
    cr, dr, tm = sc["cron"], sc["drift"], sc["timers"]
    lines = [
        f"hygiene scorecard {sc['ts']}",
        f"  disk: free={d['free_gb']}GB used={d['used_pct']}%",
        f"  worktrees: {w['entries']} (budget {w['max_gb']}GB, "
        f"orphan>{w['orphan_max_age_days']}d)",
        f"  branches: local={b['local']} merged={b['merged']} "
        f"unmerged={b['unmerged']}",
        f"  drift: drifted={dr['drifted']} last_converge={dr['converge_ts']}",
        f"  cron: {cr['enabled']}/{cr['jobs']} enabled, failing={cr['failing']}, "
        f"enabled-but-paused={cr['enabled_but_paused']}",
        f"  timers: not_enabled={len(tm['not_enabled'])}/{tm['checked']}",
    ]
    if cr["failing_names"]:
        lines.append("  failing jobs: " + ", ".join(cr["failing_names"]))
    if tm["not_enabled"]:
        lines.append("  disabled timers: " + ", ".join(tm["not_enabled"]))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", default=str(Path.home()))
    ap.add_argument("--repo", default=str(ROOT))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    sc = collect(Path(args.home).expanduser(), Path(args.repo))
    print(json.dumps(sc, indent=2) if args.json else render(sc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
