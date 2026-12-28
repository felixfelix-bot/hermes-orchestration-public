#!/usr/bin/env python3
"""approve_cron_burn.py — grant/revoke a TTL approval for a cron job's LLM burn.

Writes to ``state/fleet/burn_policy.json`` (the file burn_gate.py reads) under
``approved``, and drops a marker at ``~/.hermes/bot/burn_approved/<job>``. This
is the human escape hatch to default-deny (PLAN-cron-script-first): a job with a
live approval may wake the LLM (still subject to the hard $1/day cap).

Usage:
  approve_cron_burn.py --job <id> --ttl 1h --by operator [--reason "..."]
  approve_cron_burn.py --job <id> --revoke
  approve_cron_burn.py --list
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
POLICY = Path(os.environ.get(
    "BURN_POLICY", HOME / "hermes-orchestration/state/fleet/burn_policy.json"))
APPROVED_DIR = HOME / ".hermes/bot/burn_approved"


def _parse_ttl(ttl: str) -> timedelta:
    m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", ttl)
    if not m:
        raise SystemExit(f"bad --ttl '{ttl}' (use e.g. 30m, 1h, 2h)")
    n = int(m.group(1))
    return {"s": timedelta(seconds=n), "m": timedelta(minutes=n),
            "h": timedelta(hours=n), "d": timedelta(days=n)}[m.group(2)]


def _load() -> dict:
    return json.loads(POLICY.read_text())


def _save(p: dict) -> None:
    POLICY.write_text(json.dumps(p, indent=2) + "\n")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--job", default="")
    ap.add_argument("--ttl", default="1h")
    ap.add_argument("--by", default=os.environ.get("USER", "operator"))
    ap.add_argument("--reason", default="")
    ap.add_argument("--revoke", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--signal", default="",
                    help="one-line operator command, e.g. 'burn approve <job> 1h why'")
    a = ap.parse_args(argv)

    # Signal-style command parsing (wire the bridge's operator messages here):
    #   burn approve <job> [ttl] [reason...] | burn revoke <job> | burn list
    if a.signal:
        toks = a.signal.strip().split()
        if toks and toks[0].lower() == "burn":
            toks = toks[1:]
        verb = (toks[0].lower() if toks else "")
        if verb == "list":
            a.list = True
        elif verb in ("approve", "grant"):
            if len(toks) < 2:
                raise SystemExit("usage: burn approve <job> [ttl] [reason...]")
            a.job = toks[1]
            if len(toks) >= 3:
                a.ttl = toks[2]
            a.reason = " ".join(toks[3:])
        elif verb in ("revoke", "deny", "rm"):
            if len(toks) < 2:
                raise SystemExit("usage: burn revoke <job>")
            a.job = toks[1]
            a.revoke = True
        else:
            raise SystemExit(f"unknown burn command: {a.signal!r}")

    p = _load()
    approved = p.setdefault("approved", {})

    if a.list:
        for jid, e in sorted(approved.items()):
            print(f"{jid}  until={e.get('until')}  by={e.get('by')}  {e.get('reason','')}")
        return 0
    if not a.job:
        raise SystemExit("--job required (or --list)")

    if a.revoke:
        approved.pop(a.job, None)
        try:
            (APPROVED_DIR / a.job).unlink()
        except FileNotFoundError:
            pass
        _save(p)
        print(f"revoked {a.job}")
        return 0

    until = (datetime.now(timezone.utc) + _parse_ttl(a.ttl)).isoformat().replace("+00:00", "Z")
    approved[a.job] = {"until": until, "by": a.by, "reason": a.reason}
    _save(p)
    APPROVED_DIR.mkdir(parents=True, exist_ok=True)
    (APPROVED_DIR / a.job).write_text(until + "\n")
    print(f"approved {a.job} until {until} by {a.by}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
