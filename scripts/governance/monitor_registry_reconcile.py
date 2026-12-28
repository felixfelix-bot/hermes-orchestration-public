#!/usr/bin/env python3
"""monitor_registry_reconcile.py — converge the live cron store to the registry.

PLAN: docs/PLAN-router-monitor-integrity-2026-09-27.md §3/§4/§6 (Layer 1).

``scripts/governance/ensure_cron.py`` *creates* a missing job, but it cannot
change an existing one: a job registered months ago with ``--deliver local`` stays
local for ever. That is exactly how ``Pricing health monitor`` (15 runs, 0
completions) and ``funding-price-watch`` stayed dark, and how three frozen
registrations (``provider-funded-watch``, ``deepseek-pricing-watch``,
``cheap-provider-hunt``) sat in the store with no repo-side record.

So the registry (``state/fleet/monitor_registry.json``) is the declarative truth
and this is its convergence step, driven only through the ``hermes`` CLI:

  * ``disposition: retired``  -> remove the live job (its row records why)
  * ``deliver_expectation: operator`` and a mismatched live ``deliver``
                              -> ``hermes cron edit <id> --deliver <target>``

Dry-run by default; ``--apply`` performs the changes. Idempotent: a second run
against a converged store reports ``no changes``. Never writes ``jobs.json``
directly (the cron daemon owns that file; a raw write races the scheduler).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_REGISTRY = REPO_ROOT / "state" / "fleet" / "monitor_registry.json"
DEFAULT_JOBS = Path(os.path.expanduser(
    "~/.hermes/profiles/manager/cron/jobs.json"))


def load_registry(path: Path) -> list[dict]:
    data = json.loads(Path(path).read_text())
    rows = data.get("monitors") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise SystemExit(f"monitor_registry_reconcile: {path}: no 'monitors' list")
    return rows


def load_jobs(path: Path) -> list[dict]:
    data = json.loads(Path(path).read_text())
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return jobs or []


def plan(rows: list[dict], jobs: list[dict]) -> list[dict]:
    """Desired-state diff: [{action, name, job_id, from, to, why}]."""
    by_name = {j.get("name"): j for j in jobs}
    actions: list[dict] = []
    for row in rows:
        name = row.get("name")
        job = by_name.get(name)
        if row.get("disposition") == "retired":
            if job is not None:
                actions.append({
                    "action": "remove", "name": name, "job_id": job.get("id"),
                    "from": f"enabled={job.get('enabled')} "
                            f"paused={bool(job.get('paused'))}",
                    "to": "(removed)",
                    "why": row.get("note") or "retired by the monitor registry",
                })
            continue
        if job is None:
            continue  # creation is ensure_cron.py's job, not this script's
        want = row.get("deliver")
        have = job.get("deliver")
        if (row.get("deliver_expectation") == "operator" and want
                and have != want):
            actions.append({
                "action": "edit-deliver", "name": name, "job_id": job.get("id"),
                "from": have, "to": want,
                "why": ("a monitor must deliver to its reader (PLAN §2.5); "
                        "local = no reader"),
            })
    return actions


def run_hermes(bin_path: str, hermes_home: str | None, *args) -> subprocess.CompletedProcess:
    cmd = [bin_path, "cron", *args]
    env = dict(os.environ)
    if hermes_home:
        env["HERMES_HOME"] = hermes_home
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)


def apply_actions(actions: list[dict], bin_path: str,
                  hermes_home: str | None) -> tuple[list[str], list[str]]:
    done: list[str] = []
    failed: list[str] = []
    for a in actions:
        if a["action"] == "remove":
            r = run_hermes(bin_path, hermes_home, "remove", a["job_id"])
        elif a["action"] == "edit-deliver":
            r = run_hermes(bin_path, hermes_home, "edit", a["job_id"],
                           "--deliver", a["to"])
        else:
            failed.append(f"{a['name']}: unknown action {a['action']}")
            continue
        if r.returncode == 0:
            done.append(f"applied: {a['action']} '{a['name']}' {a['from']} -> {a['to']}")
        else:
            failed.append(f"failed: {a['action']} '{a['name']}': "
                          f"{(r.stderr or r.stdout).strip()[:200]}")
    return done, failed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    ap.add_argument("--jobs", default=str(DEFAULT_JOBS))
    ap.add_argument("--hermes-bin", default="hermes")
    ap.add_argument("--hermes-home", default=None)
    ap.add_argument("--apply", action="store_true",
                    help="perform the changes (default: dry-run)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    jobs_path = Path(args.jobs)
    if not jobs_path.exists():
        print(f"monitor_registry_reconcile: no cron store at {jobs_path} "
              f"(fresh machine: ensure_cron creates jobs first)", file=sys.stderr)
        return 0

    actions = plan(load_registry(Path(args.registry)), load_jobs(jobs_path))
    if args.json:
        print(json.dumps(actions, indent=1))
        if not args.apply:
            return 0

    if not actions:
        if not args.json:
            print("monitor_registry_reconcile: no changes")
        return 0

    if not args.apply:
        for a in actions:
            print(f"plan: {a['action']} '{a['name']}' ({a['from']} -> {a['to']}) "
                  f"— {a['why']}")
        print(f"monitor_registry_reconcile: {len(actions)} change(s) planned "
              f"(dry-run; pass --apply)")
        return 0

    done, failed = apply_actions(actions, args.hermes_bin, args.hermes_home)
    for line in done:
        print(line)
    for line in failed:
        print(line, file=sys.stderr)
    print(f"monitor_registry_reconcile: {len(done)} applied, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
