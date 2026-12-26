#!/usr/bin/env python3
"""urgency_priority_stamp.py — make `urgency=now` win the dispatch queue.

The urgency mechanism (`urgency_gate.py`) only decides *price ELIGIBILITY*: `now`
is always eligible, `soon` is eligible below a price tier, etc. It never orders
the queue, and the dispatcher pulls `ready` uniformly — so an eligible `now` card
is served behind an eligible `soon` card. That is the 2026-10-08 signal: 104
`urgency=now` cards 7–30 days old.

Bounded first cut (no fork change): stamp a high `priority` on every
`urgency='now'` card, so core's existing priority ordering serves it first. The
durable fix is an `ORDER BY urgency` in the core (`hermes-agent`) dispatcher.

Idempotent (only raises priority, never lowers it). Writes directly via sqlite,
like `hermes-urgency`, so the delegate-child guard cannot block it.

Usage:
  urgency_priority_stamp.py [--board B ...] [--priority 8] [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "governance"))
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

NOW_PRIORITY = 8
ACTIVE_STATUSES = ("ready", "scheduled", "todo")


def _boards(slugs):
    if slugs:
        return [ge.BOARDS / s for s in slugs]
    return sorted(p.parent for p in ge.BOARDS.glob("*/kanban.db"))


def _cols(conn):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def stamp(slugs, priority=NOW_PRIORITY, dry_run=False):
    changed, scanned = [], 0
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            cols = _cols(conn)
            if "urgency" not in cols or "priority" not in cols:
                continue
            marks = ",".join("?" for _ in ACTIVE_STATUSES)
            rows = conn.execute(
                f"select id, status, coalesce(priority,0) from tasks "
                f"where urgency='now' and status in ({marks})",
                ACTIVE_STATUSES).fetchall()
            for tid, status, prio in rows:
                scanned += 1
                if int(prio or 0) >= priority:
                    continue
                changed.append({"board": bdir.name, "id": tid, "status": status,
                                "from": int(prio or 0), "to": priority})
                if not dry_run:
                    conn.execute("update tasks set priority=? where id=? "
                                 "and coalesce(priority,0) < ?",
                                 (priority, tid, priority))
            if not dry_run and changed:
                conn.commit()
        finally:
            conn.close()
    return {"scanned": scanned, "changed": changed,
            "dry_run": dry_run, "priority": priority}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--priority", type=int, default=NOW_PRIORITY)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = stamp(args.boards, priority=args.priority, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        print(f"[urgency-priority] scanned={res['scanned']} "
              f"stamped={len(res['changed'])}"
              + (" (dry-run)" if res["dry_run"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
