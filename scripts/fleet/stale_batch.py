#!/usr/bin/env python3
"""stale_batch.py — move a report batch to blocked/stale, then archive later.

This is deliberately manifest-driven:

  * `move` reads `stale_report.json`, records every card's previous state, and
    moves it to `blocked` + `block_kind=stale`.
  * `archive` reads the same manifest and archives only entries whose
    `archive_after` has passed AND whose card is still in the stale queue. An
    operator-approved card (status back to ready) is skipped.

No card is ever deleted.

Usage:
  stale_batch.py move --manifest PATH [--from-report PATH]
      [--batch-id ID] [--grace-days 14] [--apply] [--json]
  stale_batch.py archive --manifest PATH [--apply] [--json]
  stale_batch.py status --manifest PATH [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS = Path(os.environ.get("STALE_BATCH_BOARDS", HERMES / "kanban" / "boards"))
REPORT = Path(os.environ.get("STALE_BATCH_REPORT", HERMES / "bot" / "stale_report.json"))
LOG = Path(os.environ.get("STALE_BATCH_LOG", HERMES / "bot" / "stale_batch.jsonl"))
STALE_KIND = "stale"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def _log(rec: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _db(board: str) -> Path:
    return BOARDS / board / "kanban.db"


def _task(board: str, tid: str) -> dict | None:
    db = _db(board)
    if not db.exists():
        return None
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    r = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    c.close()
    return dict(r) if r else None


def _move_one(board: str, tid: str, reason: str, batch_id: str,
              apply: bool) -> tuple[bool, str, dict | None]:
    db = _db(board)
    if not db.exists():
        return False, "board_db_missing", None
    c = sqlite3.connect(str(db), timeout=15)
    c.row_factory = sqlite3.Row
    try:
        row = c.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not row:
            return False, "task_missing", None
        task = dict(row)
        if task.get("worker_pid"):
            try:
                os.kill(int(task["worker_pid"]), 0)
                return False, "live_worker", task
            except (OSError, ValueError):
                pass
        if str(task.get("status") or "") in ("done", "archived", "completed"):
            return False, f"terminal:{task.get('status')}", task
        if str(task.get("block_kind") or "").lower() == STALE_KIND:
            return False, "already_stale", task
        if not apply:
            return True, "would_move", task
        c.execute(
            "UPDATE tasks SET status='blocked', block_kind=?, "
            "last_failure_error=?, consecutive_failures=0, worker_pid=NULL, "
            "claim_lock=NULL, claim_expires=NULL, last_heartbeat_at=NULL "
            "WHERE id=?",
            (STALE_KIND, f"stale: {reason}", tid),
        )
        c.execute(
            "INSERT INTO task_events(task_id,run_id,kind,payload,created_at) "
            "VALUES(?,NULL,'blocked',?,strftime('%Y-%m-%d %H:%M:%S','now'))",
            (tid, json.dumps({"kind": STALE_KIND, "reason": reason,
                              "batch_id": batch_id}, sort_keys=True)),
        )
        c.commit()
        return True, "moved", task
    finally:
        c.close()


def cmd_move(args) -> int:
    report = _read(Path(args.from_report), {})
    rows = report.get("rows") if isinstance(report, dict) else report
    if not isinstance(rows, list):
        print(f"invalid report: {args.from_report}", file=sys.stderr)
        return 2
    now = time.time()
    archive_after = now + float(args.grace_days) * 86400.0
    entries, moved, skipped = [], 0, 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        board, tid = str(row.get("board") or ""), str(row.get("id") or "")
        if not (board and tid):
            continue
        ok, why, task = _move_one(board, tid, args.reason, args.batch_id,
                                  args.apply)
        if task is None:
            skipped += 1
            continue
        if not ok:
            skipped += 1
            _log({"ts": now, "board": board, "task": tid,
                  "action": "skip", "reason": why})
            continue
        moved += 1
        entries.append({
            "board": board,
            "task": tid,
            "title": task.get("title") or "",
            "previous_status": task.get("status"),
            "previous_block_kind": task.get("block_kind"),
            "created_at": task.get("created_at"),
            "created_by": task.get("created_by"),
            "moved_at": now,
            "archive_after": archive_after,
            "reason": args.reason,
        })
        _log({"ts": now, "board": board, "task": tid,
              "action": "moved" if args.apply else "would_move",
              "reason": args.reason, "batch_id": args.batch_id})
    if args.apply:
        manifest = {
            "batch_id": args.batch_id,
            "reason": args.reason,
            "created_at": now,
            "grace_days": float(args.grace_days),
            "archive_after": archive_after,
            "count": len(entries),
            "entries": entries,
        }
        _write(Path(args.manifest), manifest)
    result = {"apply": bool(args.apply), "moved": moved,
              "skipped": skipped, "manifest": args.manifest,
              "archive_after": archive_after}
    print(json.dumps(result, indent=1) if args.json else result)
    return 0


def cmd_archive(args) -> int:
    manifest = _read(Path(args.manifest), {})
    entries = manifest.get("entries") if isinstance(manifest, dict) else []
    if not isinstance(entries, list):
        print(f"invalid manifest: {args.manifest}", file=sys.stderr)
        return 2
    now = time.time()
    default_after = float(manifest.get("archive_after") or 0)
    archived, skipped = [], []
    for entry in entries:
        board, tid = str(entry.get("board") or ""), str(entry.get("task") or "")
        if not (board and tid):
            continue
        after = float(entry.get("archive_after") or default_after or 0)
        if after > now:
            skipped.append({"board": board, "task": tid,
                            "reason": "grace_period"})
            continue
        task = _task(board, tid)
        if not task:
            skipped.append({"board": board, "task": tid,
                            "reason": "task_missing"})
            continue
        if str(task.get("status") or "") != "blocked" or \
                str(task.get("block_kind") or "").lower() != STALE_KIND:
            skipped.append({"board": board, "task": tid,
                            "reason": f"not_stale:{task.get('status')}"})
            continue
        if not args.apply:
            archived.append({"board": board, "task": tid,
                             "reason": "would_archive"})
            continue
        db = _db(board)
        c = sqlite3.connect(str(db), timeout=15)
        try:
            c.execute(
                "UPDATE tasks SET status='archived', block_kind=NULL, "
                "worker_pid=NULL, claim_lock=NULL, claim_expires=NULL, "
                "last_heartbeat_at=NULL WHERE id=?",
                (tid,),
            )
            c.execute(
                "INSERT INTO task_events(task_id,run_id,kind,payload,created_at) "
                "VALUES(?,NULL,'archived',?,strftime('%Y-%m-%d %H:%M:%S','now'))",
                (tid, json.dumps({"by": "stale_batch",
                                  "batch_id": manifest.get("batch_id"),
                                  "reason": "grace_period_expired"},
                                 sort_keys=True)),
            )
            c.commit()
        finally:
            c.close()
        archived.append({"board": board, "task": tid,
                         "reason": "archived"})
        _log({"ts": now, "board": board, "task": tid,
              "action": "archived", "batch_id": manifest.get("batch_id")})
    result = {"apply": bool(args.apply), "archived": len(archived),
              "skipped": len(skipped), "archived_items": archived[:50],
              "skipped_items": skipped[:50]}
    print(json.dumps(result, indent=1) if args.json else result)
    return 0


def cmd_status(args) -> int:
    manifest = _read(Path(args.manifest), {})
    entries = manifest.get("entries") if isinstance(manifest, dict) else []
    entries = entries if isinstance(entries, list) else []
    now = time.time()
    due = [e for e in entries
           if float(e.get("archive_after") or manifest.get("archive_after") or 0) <= now]
    payload = {"manifest": args.manifest, "batch_id": manifest.get("batch_id"),
               "count": len(entries), "archive_due": len(due),
               "archive_after": manifest.get("archive_after")}
    print(json.dumps(payload, indent=1) if args.json else payload)
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("move")
    m.add_argument("--manifest", required=True)
    m.add_argument("--from-report", default=str(REPORT))
    m.add_argument("--batch-id", default="generated-20261029")
    m.add_argument("--reason", default="generated_bulk_stale_20261029")
    m.add_argument("--grace-days", type=float, default=14.0)
    m.add_argument("--apply", action="store_true")
    m.add_argument("--json", action="store_true")
    m.set_defaults(fn=cmd_move)
    a = sub.add_parser("archive")
    a.add_argument("--manifest", required=True)
    a.add_argument("--apply", action="store_true")
    a.add_argument("--json", action="store_true")
    a.set_defaults(fn=cmd_archive)
    s = sub.add_parser("status")
    s.add_argument("--manifest", required=True)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
