#!/usr/bin/env python3
"""blocked_recheck.py — release completion-pending cards when their gate clears.

gate_tick parks a done-but-ungated card as status='blocked', block_kind=
'completion' (distinct from an operator block). Those cards can only come back
when the missing evidence exists — e.g. a cold cross-family review becomes
possible after a provider outage, or an operator answers a decision. Nothing
currently re-checks them, so the chain stalls until a human notices.

This sweeper re-evaluates every completion-shaped card against the gates and
flips it back to 'done' (clearing block_kind) when it passes. "Completion-shaped"
= `block_kind='completion'` OR `completed_at` is set, so a card that was blocked
by an older/other writer *after* it completed (the completed-but-blocked class,
`completed-but-blocked-writeback.md`) is also released instead of freezing
forever. Non-completion, never-completed blocks (dependency/operator) are left
alone; a card with a live `worker_pid` and a `fleet-offload:<node>` handshake are
never touched.

Idempotent, no-op when nothing changes.

Usage:
  blocked_recheck.py [--board B ...] [--report] [--json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "governance"))
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

RELEASABLE = ("pass", "grandfathered", "waived")


def _boards(slugs):
    if slugs:
        return [ge.BOARDS / s for s in slugs]
    return sorted(p.parent for p in ge.BOARDS.glob("*/kanban.db"))


def _cols(conn):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def _has_table(conn, name):
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _block_reason(conn, tid):
    """Newest blocked event + newest comment text (for the fleet-offload guard)."""
    parts = []
    if _has_table(conn, "task_events"):
        try:
            row = conn.execute(
                "select coalesce(payload,'') from task_events where task_id=? "
                "and kind='blocked' order by id desc limit 1", (tid,)).fetchone()
            if row:
                parts.append(row[0] or "")
        except sqlite3.Error:
            pass
    if _has_table(conn, "task_comments"):
        try:
            row = conn.execute(
                "select coalesce(body,'') from task_comments where task_id=? "
                "order by created_at desc limit 1", (tid,)).fetchone()
            if row:
                parts.append(row[0] or "")
        except sqlite3.Error:
            pass
    return "\n".join(parts).lower()


def _comment(conn, tid, body):
    conn.execute(
        "insert into task_comments (task_id, author, body, created_at) "
        "values (?,?,?,?)", (tid, "blocked-recheck", body, int(time.time())))


def _candidates(conn):
    """Completion-shaped blocked cards; tolerant of missing columns."""
    cols = _cols(conn)
    has_bk = "block_kind" in cols
    has_ca = "completed_at" in cols
    has_wp = "worker_pid" in cols
    sel = "id"
    sel += ", coalesce(block_kind,'')" if has_bk else ", ''"
    sel += ", completed_at" if has_ca else ", NULL"
    sel += ", worker_pid" if has_wp else ", NULL"
    where = "status='blocked' and ("
    where += "coalesce(block_kind,'')='completion'"
    if has_ca:
        where += " or completed_at is not null"
    where += ")"
    try:
        return conn.execute(f"select {sel} from tasks where {where}").fetchall()
    except sqlite3.Error:
        return []


def recheck(slugs, gates, report=False):
    released, held = [], []
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            for tid, block_kind, completed_at, worker_pid in _candidates(conn):
                if worker_pid:
                    held.append({"board": bdir.name, "id": tid,
                                 "why": "live-worker"})
                    continue
                if "fleet-offload:" in _block_reason(conn, tid):
                    held.append({"board": bdir.name, "id": tid,
                                 "why": "fleet-offload-handshake"})
                    continue
                res = ge.evaluate_task(bdir.name, tid, gates)
                verdict = res.get("verdict")
                if verdict in RELEASABLE:
                    if not report:
                        _comment(conn, tid, "blocked-recheck: completion gates "
                                            "now satisfied — releasing to done.")
                        conn.execute("update tasks set status='done', "
                                     "block_kind=NULL where id=?", (tid,))
                        conn.commit()
                    released.append({"board": bdir.name, "id": tid,
                                     "verdict": verdict})
        finally:
            conn.close()
    return released


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    gates = ge.load_gates()
    rel = recheck(args.boards, gates, report=args.report)
    if args.json:
        print(json.dumps(rel, indent=1))
    elif rel:
        for r in rel:
            print(f"[blocked-recheck] released {r['board']}/{r['id']} "
                  f"(verdict={r['verdict']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
