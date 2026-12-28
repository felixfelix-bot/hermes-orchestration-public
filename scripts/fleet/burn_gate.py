#!/usr/bin/env python3
"""burn_gate.py — default-deny gate for LLM token burn (PLAN-cron-script-first).

Exit 0 = allow; exit 1 = deny (reason on stderr). Script-only (non-LLM) work is
never gated. Rules, in order:
  1. policy disabled            -> allow
  2. frozen marker present      -> DENY
  3. daily spend >= cap (non-urgent) -> DENY
  4. dispatch (card work)       -> allow (dispatcher already scopes to cards)
  5. not an LLM action          -> allow
  6. urgent allowlist           -> allow
  7. approved & not expired     -> allow
  8. card-backed marker present -> allow
  9. otherwise                  -> DENY (default)

Usage:
  burn_gate.py --kind job --llm --job <id>
  burn_gate.py --kind job --llm --wrapper costhold-foo.sh   # maps wrapper->job
  burn_gate.py --kind dispatch
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
POLICY = Path(os.environ.get(
    "BURN_POLICY", HOME / "hermes-orchestration/state/fleet/burn_policy.json"))
COST_HOLD = HOME / "hermes-orchestration/state/fleet/cost_hold.json"
JOBS = HOME / ".hermes/profiles/manager/cron/jobs.json"
FROZEN = Path(os.environ.get("BURN_FROZEN_MARKER", HOME / ".hermes/bot/.dispatch_frozen"))
USAGE = HOME / ".hermes/bot/zai_usage.db"
APPROVED_DIR = HOME / ".hermes/bot/burn_approved"


def load_policy() -> dict:
    try:
        return json.loads(POLICY.read_text())
    except Exception:
        # Fail closed: default-deny with a $1 cap.
        return {"enabled": True, "default": "deny", "daily_usd_cap": 1.0,
                "urgent_allowlist": [], "approved": {}, "card_backed": True}


def today_usd() -> float:
    try:
        c = sqlite3.connect("file:%s?mode=ro" % USAGE, uri=True)
        r = c.execute("select coalesce(sum(cost_usd),0) from api_calls "
                      "where ts>=strftime('%s','now','start of day')").fetchone()
        c.close()
        return float(r[0] or 0.0)
    except Exception:
        return 0.0


def wrapper_job(wrapper: str) -> str:
    """Map a costhold wrapper filename back to its job id via cost_hold.json."""
    try:
        d = json.loads(COST_HOLD.read_text())
        for jid, w in (d.get("jobs") or {}).items():
            if os.path.basename(str(w)) == os.path.basename(wrapper):
                return str(jid)
    except Exception:
        pass
    return ""


def approved_ok(policy: dict, job: str) -> bool:
    entry = (policy.get("approved") or {}).get(job)
    if not entry:
        return False
    try:
        until = entry.get("until")
        if not until:
            return False
        return datetime.fromisoformat(str(until).replace("Z", "+00:00")) > datetime.now(timezone.utc)
    except Exception:
        return False


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", default="")
    ap.add_argument("--wrapper", default="")
    ap.add_argument("--kind", choices=["job", "dispatch"], default="job")
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--card", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)

    policy = load_policy()
    if not policy.get("enabled", True):
        return 0

    def deny(reason: str) -> int:
        if not a.quiet:
            print(f"burn_gate: DENY {reason}", file=sys.stderr)
        return 1

    if FROZEN.exists():
        return deny("frozen")

    job = a.job or (wrapper_job(a.wrapper) if a.wrapper else "")
    urgent = bool(job) and job in (policy.get("urgent_allowlist") or [])

    # Script-only work (no LLM) is never gated.
    if a.kind == "job" and not a.llm:
        return 0

    # Hard daily ceiling: any actual burn is denied once the cap is reached,
    # except the urgent allowlist (availability/safety).
    cap = float(policy.get("daily_usd_cap", 1.0))
    spent = today_usd()
    if spent >= cap and not urgent:
        return deny(f"daily cap ${cap:.2f} reached (spent ${spent:.2f})")

    if a.kind == "dispatch":
        return 0  # under cap, not frozen; the dispatcher scopes to real cards
    if urgent:
        return 0
    if approved_ok(policy, job):
        return 0
    if policy.get("card_backed") and a.card:
        return 0
    if job and (APPROVED_DIR / job).exists():
        return 0
    return deny(f"default-deny (job={job or '?'} needs human approval or a card)")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
