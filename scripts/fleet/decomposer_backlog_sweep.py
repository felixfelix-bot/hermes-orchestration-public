#!/usr/bin/env python3
"""decomposer_backlog_sweep.py — archive stale auto-decomposer leftovers.

The runaway auto-decomposer left ~1,000 open cards in `triage`/`todo`/`blocked`
(see docs/PLAN-card-hygiene-and-decomposer-reform.md). This is the guarded,
reversible cleanup: archive auto-decomposer cards that are

  * older than `--age-days` (default 7),
  * have no live `worker_pid`, and
  * have no open (non-terminal) children,

citing the evidence in a comment. Report-only by default; `--apply` archives.

Usage:
  decomposer_backlog_sweep.py [--statuses triage,todo,blocked] [--age-days 7]
                              [--boards-dir DIR] [--json] [--apply] [--no-write]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import os
import sqlite3
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_BOARDS = HERMES / "kanban" / "boards"
CREATOR = "auto-decomposer"
TERMINAL = ("done", "archived")


def _to_epoch(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        return _dt.datetime.fromisoformat(
            str(v).strip().replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _has_table(conn, name):
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _open_children(conn, tid):
    if not _has_table(conn, "task_links"):
        return 0
    n = 0
    try:
        rows = conn.execute(
            "select child_id from task_links where parent_id=?", (tid,)
        ).fetchall()
    except sqlite3.Error:
        return 0
    for (child,) in rows:
        try:
            r = conn.execute("select status from tasks where id=?",
                             (child,)).fetchone()
        except sqlite3.Error:
            continue
        if r and r[0] not in TERMINAL:
            n += 1
    return n


def scan(boards_dir, *, statuses=("triage", "todo", "blocked"),
         age_days=7, now=None):
    """Return candidate dicts (auto-decomposer, stale, no worker/children)."""
    now = float(now if now is not None else _dt.datetime.now(
        _dt.timezone.utc).timestamp())
    cutoff_days = age_days
    out = []
    for db in sorted(glob.glob(str(Path(boards_dir) / "*/kanban.db"))):
        board = os.path.basename(os.path.dirname(db))
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            if not _has_table(conn, "tasks"):
                continue
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            if "status" not in cols:
                continue
            marks = ",".join("?" for _ in statuses)
            sel = "id, coalesce(status,''), created_at"
            sel += ", coalesce(worker_pid,0)" if "worker_pid" in cols else ", 0"
            try:
                rows = conn.execute(
                    f"select {sel} from tasks where created_by=? "
                    f"and status in ({marks})",
                    (CREATOR, *statuses)).fetchall()
            except sqlite3.Error:
                continue
            for tid, status, created_at, worker_pid in rows:
                ts = _to_epoch(created_at)
                if ts is None:
                    continue
                age_d = (now - ts) / 86400.0
                if age_d < cutoff_days:
                    continue
                if worker_pid:
                    continue
                kids = _open_children(conn, tid)
                if kids:
                    continue
                out.append({"board": board, "id": tid, "status": status,
                            "age_days": round(age_d, 1)})
        finally:
            conn.close()
    return out


def apply(candidates, boards_dir, now=None):
    now = int(now if now is not None else _dt.datetime.now(
        _dt.timezone.utc).timestamp())
    archived = []
    for c in candidates:
        db = Path(boards_dir) / c["board"] / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            conn.execute(
                "insert into task_comments (task_id, author, body, created_at) "
                "values (?,?,?,?)",
                (c["id"], "decomposer-sweep",
                 f"decomposer-backlog-sweep: stale auto-decomposer card "
                 f"({c['age_days']}d, no worker, no open children). "
                 f"Archived (reversible).", now))
            conn.execute("update tasks set status='archived', completed_at="
                         "coalesce(completed_at,?) where id=? and "
                         "coalesce(worker_pid,0)=0", (now, c["id"]))
            conn.commit()
            archived.append(c)
        except sqlite3.Error:
            conn.rollback()
        finally:
            conn.close()
    return archived


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--boards-dir", default=str(DEFAULT_BOARDS))
    ap.add_argument("--statuses", default="triage,todo,blocked")
    ap.add_argument("--age-days", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)
    statuses = tuple(s.strip() for s in args.statuses.split(",") if s.strip())
    cands = scan(args.boards_dir, statuses=statuses, age_days=args.age_days)
    done = []
    if args.apply:
        done = apply(cands, args.boards_dir)
    if args.json:
        print(json.dumps({"candidates": cands, "archived": done}, indent=1))
    else:
        action = "archived" if args.apply else "would archive"
        print(f"[decomposer-sweep] {len(cands)} candidate(s); "
              f"{action} {len(done) if args.apply else 0}")
        for c in cands:
            print(f"  {c['board']}/{c['id']} {c['status']} age={c['age_days']}d")
    if not args.no_write and not args.json:
        out = HERMES / "logs" / "decomposer-backlog.json"
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(
                {"candidates": cands, "archived": done}, indent=1))
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
