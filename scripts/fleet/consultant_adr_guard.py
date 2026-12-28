#!/usr/bin/env python3
"""consultant_adr_guard.py — make cron-scheduled consultants ADR-aware.

Consultant / dispatch cron jobs (e.g. `resource-remediation-consultant`,
`pricing-profitability-review`, `*-dispatch`) run as agents and can *change*
things. They must not clobber working state and must enforce our ADRs. This
prepends a mandatory ADR-governance preamble to matching job prompts,
idempotently (detects an existing preamble marker and replaces in place).

Dry-run by default; `--apply` writes (with a timestamped backup). Pure logic in
`apply_preamble()` for testing.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path

MARKER = "[ADR GOVERNANCE — MANDATORY]"

PREAMBLE = f"""{MARKER}
Before acting, read the ADRs (`merchant-routing-engine/docs/adr/`,
`hermes-orchestration/docs/adr/`) and `hermes-orchestration/DECISIONS.md`.
You MUST enforce them:
- Never clobber working state: edit the REPO, use `pr/` branches and review;
  never edit the live copy directly; never force-push.
- If a requested change would violate an ADR, STOP and report which ADR and why.
- If new rules are needed, PROPOSE a new ADR (Context/Decision/Consequences)
  instead of acting unilaterally.
- Cite the ADR you are enforcing in any change you make.
"""

# Name substrings that mark an ADR-governed consultant/dispatch job.
MATCH_SUBSTRINGS = (
    "consultant", "remediation", "dispatch", "remediation",
    "pipeline advancer", "review", "watchdog", "-watch", "triage",
)


def matches(name: str) -> bool:
    n = (name or "").lower()
    return any(s in n for s in MATCH_SUBSTRINGS)


def apply_preamble(prompt: str) -> str:
    """Return *prompt* with exactly one ADR preamble at the top (idempotent)."""
    p = prompt or ""
    if MARKER in p:
        # Strip an existing preamble block (marker .. first blank line after it)
        # and re-add the current version so updates propagate.
        idx = p.index(MARKER)
        rest = p[idx:]
        parts = rest.split("\n\n", 1)
        body = parts[1] if len(parts) > 1 else ""
        return PREAMBLE + ("\n" + body.lstrip("\n") if body else "")
    if not p.strip():
        return PREAMBLE
    return PREAMBLE + "\n" + p


def _load(path: Path):
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return data, None
    return data.get("jobs", []), data


def run(jobs_path: Path, *, apply: bool = False, only: list[str] | None = None) -> dict:
    jobs, wrap = _load(jobs_path)
    changed = []
    for j in jobs:
        name = j.get("name", "")
        if not matches(name):
            continue
        if only and name not in only:
            continue
        before = j.get("prompt") or ""
        after = apply_preamble(before)
        if after != before:
            j["prompt"] = after
            changed.append(name)
    if apply and changed:
        ts = time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(jobs_path, jobs_path.with_name(f"{jobs_path.name}.bak-adr-{ts}"))
        if wrap is None:
            out = jobs
        else:
            wrap["jobs"] = jobs
            wrap["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            out = wrap
        jobs_path.write_text(json.dumps(out, indent=1))
    return {"matched_changed": changed, "applied": apply and bool(changed)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only", nargs="*", default=None)
    args = ap.parse_args()
    rep = run(Path(args.jobs).expanduser(), apply=args.apply, only=args.only)
    print(json.dumps(rep, indent=2))
    if not args.apply:
        print("(dry-run — pass --apply to write)")


if __name__ == "__main__":
    main()
