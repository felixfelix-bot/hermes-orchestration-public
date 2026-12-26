#!/usr/bin/env python3
"""burn_report.py — daily token-burn report (PLAN-cron-script-first).

Script-only (no LLM): reads the proxy ledger and the burn policy and prints a
short operator report. Runs as a no_agent cron; empty/quiet days print a
one-liner.

Usage: burn_report.py [--db PATH] [--policy PATH] [--hours 24]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections import Counter
from pathlib import Path

HOME = Path.home()
DEFAULT_DB = HOME / ".hermes/bot/zai_usage.db"
DEFAULT_POLICY = HOME / "hermes-orchestration/state/fleet/burn_policy.json"


def load_policy(p: Path) -> dict:
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--policy", default=str(DEFAULT_POLICY))
    ap.add_argument("--hours", type=int, default=24)
    a = ap.parse_args(argv)

    policy = load_policy(Path(a.policy))
    since = int(time.time()) - a.hours * 3600
    try:
        c = sqlite3.connect("file:%s?mode=ro" % a.db, uri=True)
    except Exception as e:
        print(f"burn report: cannot open ledger ({e})")
        return 0

    rows = list(c.execute(
        "select caller, cost_usd, prompt_tokens from api_calls where ts>=?", (since,)))
    c.close()

    def klass(caller: str | None) -> str:
        if not caller:
            return "unattributed"
        if caller.startswith("tunnel:"):
            return "tunnel:" + caller.split(":", 1)[1]
        if caller.startswith("ua:"):
            return "ua(other)"
        return "local(pid)"

    by = Counter()
    usd = Counter()
    tok = Counter()
    for caller, cost, ptok in rows:
        k = klass(caller)
        by[k] += 1
        usd[k] += float(cost or 0)
        tok[k] += int(ptok or 0)

    total_usd = sum(usd.values())
    cap = policy.get("daily_usd_cap")
    frozen = (HOME / ".hermes/bot/.dispatch_frozen").exists()
    approved = policy.get("approved") or {}
    lines = [
        f"Burn report ({a.hours}h): {len(rows)} calls, ${total_usd:.2f}"
        + (f" / cap ${cap}" if cap is not None else "")
        + ("  [FROZEN]" if frozen else ""),
    ]
    for k, n in by.most_common():
        lines.append(f"  {k:14s} {n:5d} calls  ${usd[k]:.2f}  {tok[k]:,} ptok")
    if approved:
        lines.append("  approvals: " + ", ".join(f"{j}->{v.get('until')}" for j, v in approved.items()))
    else:
        lines.append("  approvals: none (default-deny)")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
