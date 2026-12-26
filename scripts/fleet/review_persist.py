#!/usr/bin/env python3
"""review_persist.py — snapshot a review to a durable file (D-128 §20).

Writes the full review text to `~/reports/reviews/<board>-<tid>.md` and a
REDACTED copy to `<repo>/state/reviews/<board>-<tid>.md`, so a review is never
lost to a truncated chat message and never needs a token-wasting re-run.

Usage:
  review_persist.py <board>/<tid> [--repo-dir DIR] [--json]
  review_persist.py --all [--limit N]        # snapshot every review card
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS = HERMES / "kanban" / "boards"
REPORTS = Path.home() / "reports" / "reviews"

SECRET_RE = [
    (re.compile(r"nsec1[a-z0-9]{20,}"), "***REDACTED-NSEC***"),
    (re.compile(r"ghp_[A-Za-z0-9]{30,}"), "ghp_***REDACTED***"),
    (re.compile(r"sk-or-v1-[A-Za-z0-9-]{20,}"), "sk-or-v1-***REDACTED***"),
    (re.compile(r"sk-[A-Za-z0-9]{20,}"), "sk-***REDACTED***"),
    (re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{20,}"), "Bearer ***REDACTED***"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
                re.S), "***PRIVATE KEY REDACTED***"),
]


def redact(text: str) -> str:
    for rx, rep in SECRET_RE:
        text = rx.sub(rep, text)
    return text


def comments(board: str, tid: str) -> list[tuple[str, str, float]]:
    db = BOARDS / board / "kanban.db"
    if not db.exists():
        return []
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        rows = c.execute(
            "SELECT author, body, created_at FROM task_comments "
            "WHERE task_id=? ORDER BY created_at ASC", (tid,)).fetchall()
        c.close()
        return [(a or "?", b or "", t or 0.0) for a, b, t in rows]
    except sqlite3.Error:
        return []


def persist(board: str, tid: str, repo_dir: Path) -> dict:
    rows = comments(board, tid)
    if not rows:
        return {"task": f"{board}/{tid}", "written": False, "reason": "no comments"}
    body = (f"# Review — {board}/{tid}\n"
            f"_snapshot {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}_\n\n"
            + "\n\n".join(f"## {a}\n{b}" for a, b, _ in rows) + "\n")
    REPORTS.mkdir(parents=True, exist_ok=True)
    full = REPORTS / f"{board}-{tid}.md"
    full.write_text(body)
    red = repo_dir / "state" / "reviews" / f"{board}-{tid}.md"
    red.parent.mkdir(parents=True, exist_ok=True)
    red.write_text(redact(body))
    return {"task": f"{board}/{tid}", "written": True, "bytes": len(body),
            "full": str(full), "redacted": str(red)}


def all_review_cards(limit: int) -> list[tuple[str, str]]:
    out = []
    for db in sorted(BOARDS.glob("*/kanban.db")):
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            for (tid,) in c.execute(
                    "SELECT id FROM tasks WHERE title LIKE '%review%' "
                    "ORDER BY coalesce(completed_at, created_at) DESC LIMIT ?",
                    (limit,)):
                out.append((db.parent.name, tid))
            c.close()
        except sqlite3.Error:
            continue
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("task", nargs="?", help="<board>/<tid>")
    ap.add_argument("--repo-dir", default=str(Path.home() / "hermes-orchestration"))
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    repo = Path(args.repo_dir)
    results = []
    if args.all:
        for b, t in all_review_cards(args.limit):
            results.append(persist(b, t, repo))
    elif args.task and "/" in args.task:
        b, t = args.task.split("/", 1)
        results.append(persist(b, t, repo))
    else:
        print("usage: review_persist.py <board>/<tid> | --all", file=sys.stderr)
        return 2
    print(json.dumps(results, indent=1) if args.json
          else "\n".join(f"[persist] {r['task']} -> {r.get('redacted', r.get('reason'))}"
                         for r in results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
