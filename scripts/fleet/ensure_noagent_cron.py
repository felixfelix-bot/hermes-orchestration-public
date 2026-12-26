#!/usr/bin/env python3
"""Ensure cron jobs are `no_agent` script jobs (idempotent).

Some crons wrap PURE LOCAL scripts but were created as AGENT jobs whose prompt
ran `zai-quota-gate.sh` first, so they silently skipped whenever the LLM quota
was exhausted — which froze the compression-threshold Kalman governors for the
whole 2026-09-20 z.ai weekly outage. This edits a job by id to `no_agent` +
`script`, and is a no-op when the job already matches.

Usage:
  ensure_noagent_cron.py --jobs <jobs.json> [--profile manager]
      [--hermes-bin hermes] --job <id>:<script> [--job <id>:<script> ...]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


def _jobs_from(data):
    if isinstance(data, dict) and "jobs" in data:
        return data["jobs"]
    return data


def cli_args_for_store(store: Path) -> tuple[list[str], dict[str, str]]:
    """Make ``hermes cron edit`` write the SAME store ``--jobs`` reads.

    The CLI resolves its cron store from the home/profile it runs under
    (t_e2f5577b round 2): a store directly under a home (``<home>/cron/
    jobs.json`` — the default-home host model) must be edited WITHOUT
    ``-p`` and with ``HERMES_HOME`` pinned to that home; a profile store
    (``<root>/profiles/<p>/cron/jobs.json``) needs ``-p <p>`` with the
    profile home pinned. The old hard-coded ``-p manager`` edited the
    manager profile store while ``--jobs`` pointed at the cron home — the
    cross-store drift class this card exists to close.

    Returns (extra argv before ``cron edit``, env overrides).
    """
    store = Path(store).expanduser().resolve()
    home = store.parent.parent  # .../cron/jobs.json -> ...
    argv: list[str] = []
    if home.parent.name == "profiles":
        argv += ["-p", home.name]
    return argv, {"HERMES_HOME": str(home)}


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", required=True)
    ap.add_argument("--job", action="append", required=True,
                    help="task id:script (repeatable)")
    ap.add_argument("--hermes-bin", default="hermes")
    ap.add_argument("--profile", default=None,
                    help="override the profile derived from --jobs (rare)")
    args = ap.parse_args(argv)

    try:
        data = json.loads(Path(args.jobs).read_text())
    except Exception as exc:  # noqa: BLE001
        print(f"[ensure-noagent] cannot read {args.jobs}: {exc}")
        return 1
    jobs = _jobs_from(data)
    by_id = {j.get("id"): j for j in jobs if isinstance(j, dict)}

    for spec in args.job:
        jid, _, script = spec.partition(":")
        job = by_id.get(jid)
        if job is None:
            print(f"[ensure-noagent] job {jid} not found; skipped")
            continue
        if job.get("no_agent") and job.get("script") == script:
            print(f"[ensure-noagent] {jid} already no_agent/{script}")
            continue
        extra, env_over = cli_args_for_store(args.jobs)
        if args.profile and "-p" not in extra:
            extra = ["-p", args.profile]
        r = subprocess.run(
            [args.hermes_bin, *extra, "cron", "edit", jid,
             "--no-agent", "--script", script],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, **env_over},
        )
        if r.returncode == 0:
            print(f"[ensure-noagent] converted {jid} -> no_agent/{script}")
        else:
            print(f"[ensure-noagent] FAILED {jid}: {r.stderr.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
