#!/usr/bin/env python3
"""verify_gate.py — surface only work that carries verification evidence.

Report-only by default. Scans boards for tasks marked `done` whose completion
evidence does not look like a passing test/smoke check, so the operator is only
notified about verified work (and genuine failures), not raw "done".

Evidence signals (case-insensitive, searched in task.result and task comments):
  verified, verification, smoke test, e2e, tests pass, passing, exit 0,
  hermes verify, pytest, npm test, cargo test, go test

Usage:
  verify_gate.py [--board SLUG ...] [--since-min N] [--json] [--enforce]
    --enforce: append a comment and block each unverified done task

See docs/PLAN-autonomous-dispatch.md (D-123).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path

HOME = Path.home()
BOARDS_DIR = HOME / ".hermes" / "kanban" / "boards"
SIGNALS = [
    "verified", "verification", "smoke test", "e2e", "end-to-end",
    "tests pass", "passing", "exit 0", "exit_code 0", "hermes verify",
    "pytest", "npm test", "cargo test", "go test",
]


def board_paths(slugs: list[str] | None) -> list[Path]:
    if slugs:
        return [BOARDS_DIR / s / "kanban.db" for s in slugs]
    return sorted(BOARDS_DIR.glob("*/kanban.db"))


def evidence_text(conn: sqlite3.Connection, task_id: str, result: str | None) -> str:
    parts = [result or ""]
    try:
        for (body,) in conn.execute(
            "select body from task_comments where task_id=? order by created_at desc limit 20",
            (task_id,),
        ):
            parts.append(body or "")
    except sqlite3.Error:
        pass
    return "\n".join(parts).lower()


def verified(text: str) -> bool:
    return any(sig in text for sig in SIGNALS)


def scan(path: Path, since_min: int) -> list[dict]:
    if not path.exists():
        return []
    cutoff = int(time.time()) - since_min * 60
    out: list[dict] = []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "select id, title, assignee, completed_at, result from tasks "
            "where status='done' and (completed_at is null or completed_at>=?)",
            (cutoff,),
        ).fetchall()
    except sqlite3.Error:
        conn.close()
        return []
    for tid, title, assignee, completed_at, result in rows:
        text = evidence_text(conn, tid, result)
        if not verified(text):
            out.append({
                "board": path.parent.name,
                "id": tid,
                "title": title,
                "assignee": assignee,
                "completed_at": completed_at,
            })
    conn.close()
    return out


def enforce(item: dict) -> None:
    conn = sqlite3.connect(str(BOARDS_DIR / item["board"] / "kanban.db"))
    try:
        conn.execute(
            "insert into task_comments (task_id, author, body, created_at) "
            "values (?,?,?,?)",
            (item["id"], "verify-gate",
             "verify-gate: no verification evidence found; blocking until a "
             "passing smoke/test check is recorded.", int(time.time())),
        )
        conn.execute("update tasks set status='blocked' where id=?", (item["id"],))
        conn.commit()
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--since-min", type=int, default=1440)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--enforce", action="store_true")
    args = ap.parse_args()

    findings: list[dict] = []
    for path in board_paths(args.boards):
        findings.extend(scan(path, args.since_min))

    if args.enforce:
        for item in findings:
            enforce(item)

    if args.json:
        print(json.dumps({"unverified": findings, "count": len(findings)}, indent=1))
    else:
        if not findings:
            print("verify-gate: all recent done tasks have verification evidence")
        for item in findings:
            print(f"[unverified] {item['board']}/{item['id']} {item['title']} "
                  f"(assignee={item['assignee']})")
        print(f"total unverified: {len(findings)}"
              + (" (blocked)" if args.enforce else " (report-only)"))
    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
