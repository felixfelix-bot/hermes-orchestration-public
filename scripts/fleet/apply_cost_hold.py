#!/usr/bin/env python3
"""apply_cost_hold.py — bind the cost-hold wake-gate wrappers to their crons.

Reads state/fleet/cost_hold.json and, for every ``<job-id>: <wrapper>`` entry,
ensures the cron job's script is that wrapper (idempotent). The wrappers
themselves decide at run time whether to suppress the agent, using the same
policy file — so role 46 only has to keep the binding, not flip it on expiry.

Usage:
  apply_cost_hold.py --policy <cost_hold.json> --jobs <jobs.json>
      [--hermes-bin hermes] [--profile manager]

Exit 0 even when individual edits fail (cron may be unavailable in dry/CI runs);
failures are printed for the Ansible log.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def jobs_map(policy: dict) -> dict:
    return {str(k): str(v) for k, v in (policy.get("jobs") or {}).items()}


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", required=True)
    ap.add_argument("--jobs", required=True)
    ap.add_argument("--hermes-bin", default="hermes")
    ap.add_argument("--profile", default="manager")
    args = ap.parse_args(argv)

    try:
        policy = json.loads(Path(args.policy).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(f"[cost-hold] cannot read policy {args.policy}: {exc}")
        return 1
    want = jobs_map(policy)

    try:
        data = json.loads(Path(args.jobs).read_text())
    except Exception as exc:  # noqa: BLE001
        print(f"[cost-hold] cannot read jobs {args.jobs}: {exc}")
        return 1
    jobs = data.get("jobs", data) if isinstance(data, dict) else data
    by_id = {j.get("id"): j for j in jobs if isinstance(j, dict)}

    for jid, wrapper in sorted(want.items()):
        job = by_id.get(jid)
        if job is None:
            print(f"[cost-hold] job {jid} not found; skipped")
            continue
        if job.get("script") == wrapper:
            print(f"[cost-hold] {jid} already bound to {wrapper}")
            continue
        r = subprocess.run(
            [args.hermes_bin, "-p", args.profile, "cron", "edit", jid,
             "--script", wrapper],
            capture_output=True, text=True, timeout=60,
        )
        if r.returncode == 0:
            print(f"[cost-hold] bound {jid} -> {wrapper}")
        else:
            print(f"[cost-hold] FAILED {jid}: {r.stderr.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
