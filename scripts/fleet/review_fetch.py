#!/usr/bin/env python3
"""review_fetch.py — retrieve a review WITHOUT re-running it (D-128 §20).

A reviewer's message can be truncated by the chat/relay display while the full
text is intact in the kanban DB or an attached file. Re-running the review to
read it wastes tokens. This prints the authoritative text from, in order:

  1. the task's attachment(s) (`attachments/<tid>/*.md|*.txt|*.json`),
  2. the task's DB comments (`task_comments`), newest last,
  3. `~/reports/reviews/*<tid>*` files.

Usage:
  review_fetch.py <board>/<tid>            # one board
  review_fetch.py <tid>                    # search all boards
  review_fetch.py <board>/<tid> --json     # {source, text}
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS = HERMES / "kanban" / "boards"
REPORTS = Path.home() / "reports" / "reviews"


def _board_dirs(board: str | None):
    if board:
        yield board, BOARDS / board
    else:
        for d in sorted(BOARDS.glob("*")):
            if d.is_dir() and (d / "kanban.db").exists():
                yield d.name, d


def _from_attachment(board: str, tid: str) -> str | None:
    adir = BOARDS / board / "attachments" / tid
    if not adir.is_dir():
        return None
    files = sorted([f for f in adir.iterdir()
                    if f.suffix.lower() in (".md", ".txt", ".json")],
                   key=lambda f: f.stat().st_mtime)
    if not files:
        return None
    return files[-1].read_text(errors="replace")


def _from_db(board: str, tid: str) -> str | None:
    db = BOARDS / board / "kanban.db"
    if not db.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        rows = c.execute(
            "SELECT author, body FROM task_comments WHERE task_id=? "
            "ORDER BY created_at ASC", (tid,)).fetchall()
        c.close()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0][1]
    return "\n\n".join(f"### {a or 'comment'}\n{b}" for a, b in rows)


def _from_reports(tid: str) -> str | None:
    hits = sorted(REPORTS.glob(f"*{tid}*"), key=lambda f: f.stat().st_mtime)
    return hits[-1].read_text(errors="replace") if hits else None


def fetch(tid: str, board: str | None = None) -> tuple[str | None, str, str]:
    """Return (text, source, board)."""
    for b, _ in _board_dirs(board):
        t = _from_attachment(b, tid)
        if t and t.strip():
            return t, "attachment", b
    for b, _ in _board_dirs(board):
        t = _from_db(b, tid)
        if t and t.strip():
            return t, "db-comment", b
    t = _from_reports(tid)
    if t:
        return t, "reports", board or "?"
    return None, "not-found", board or "?"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("task", help="<board>/<tid> or <tid>")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if "/" in args.task:
        board, tid = args.task.split("/", 1)
    else:
        board, tid = None, args.task
    text, source, board = fetch(tid, board)
    if text is None:
        print(f"review_fetch: no review found for {args.task}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"task": args.task, "board": board, "source": source,
                          "text": text}))
    else:
        print(f"# source={source} board={board} task={tid}\n")
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
