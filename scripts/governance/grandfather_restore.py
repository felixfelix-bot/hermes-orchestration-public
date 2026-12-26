#!/usr/bin/env python3
"""grandfather_restore.py — one-time D-132 repair (operator 2026-09-13).

During D-132 activation the gate-tick ran for the first time in weeks and blocked
~99 pre-existing `done` cards. The operator chose to grandfather pre-activation
cards, so this restores exactly the cards that gate-tick blocked inside the
activation window back to `done`, annotates them, and is idempotent.

Scope is deliberately tight: only tasks whose status is `blocked` AND that carry a
`gate-tick: BLOCKED` comment created within `--since-min` are touched.

Usage:
  grandfather_restore.py [--since-min 720] [--apply] [--json]
Without --apply it only reports. Targets the store resolved from HERMES_HOME
(profile dir tolerated).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path


def _resolve_hermes() -> Path:
    env = os.environ.get("HERMES_HOME")
    if env:
        p = Path(env).expanduser()
        if "profiles" in p.parts:
            i = p.parts.index("profiles")
            return Path(*p.parts[:i]) if i else Path(os.sep)
        return p
    return Path(os.path.expanduser("~/.hermes"))


HERMES = _resolve_hermes()
BOARDS = HERMES / "kanban" / "boards"

NOTE = ("gate-tick: grandfathered — restored to done. This card completed before "
        "the D-132 activation cutoff (enforce_since_ts); see "
        "docs/PLAN-fleet-governance.md Phase 11.")


def restore(since_min: int, apply: bool) -> dict:
    cutoff = int(time.time()) - since_min * 60
    restored, boards = [], {}
    for db in sorted(BOARDS.glob("*/kanban.db")):
        board = db.parent.name
        conn = sqlite3.connect(str(db))
        try:
            try:
                rows = conn.execute(
                    "select t.id from tasks t where t.status='blocked' and exists("
                    "select 1 from task_comments c where c.task_id=t.id and "
                    "c.author='gate-tick' and c.body like 'gate-tick: BLOCKED%' "
                    "and c.created_at>=?)", (cutoff,)).fetchall()
            except sqlite3.OperationalError:
                continue
            ids = [r[0] for r in rows]
            if ids and apply:
                for tid in ids:
                    conn.execute("update tasks set status='done' where id=?", (tid,))
                    conn.execute(
                        "insert into task_comments (task_id, author, body, created_at) "
                        "values (?,?,?,?)", (tid, "gate-tick", NOTE, int(time.time())))
                conn.commit()
            if ids:
                boards[board] = len(ids)
                restored.extend(f"{board}/{t}" for t in ids)
        finally:
            conn.close()
    return {"applied": apply, "since_min": since_min, "count": len(restored),
            "boards": boards, "restored": restored}


def main(argv) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since-min", type=int, default=720)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = restore(args.since_min, args.apply)
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        print(f"grandfather_restore: {'APPLIED' if args.apply else 'DRY-RUN'} "
              f"{res['count']} card(s) in {len(res['boards'])} board(s); "
              f"window={args.since_min}m")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
