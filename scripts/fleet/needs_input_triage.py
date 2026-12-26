#!/usr/bin/env python3
"""Generate a classified needs_input triage report (read-only).

Reads the weekly backlog_triage report (fresh) and writes the operator-facing
markdown. Kept read-only: it never changes a card.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict
from pathlib import Path

BOT = Path(os.path.expanduser("~/.hermes/bot"))
KANBAN = Path(os.path.expanduser("~/.hermes/kanban/boards"))
REPORT = BOT / "backlog_triage_report.json"
LEGACY_REPORT = BOT / "backlog_triage_report_after_repair.json"
OUT = BOT / "needs_input_triage.md"

OPERATOR = re.compile(
    r"waive|operator|approve|rotation|rotate|credential|secret|policy|"
    r"decision|configctl|security|audit|waiver", re.I)
REVIEW = re.compile(
    r"review|cold review|verify|validat|evidence|audit|probe|soak|"
    r"benchmark|measure", re.I)
EXTERNAL = re.compile(
    r"\bvps\d?\b|router|node-b|rig\b|ssd\b|online|emulator|apk\b|"
    r"hardware|pr #\d+|ssh\b|firmware|flash\b|jtag|imu\b", re.I)
GATED = re.compile(
    r"gated|do not dispatch|operator gate|awaiting|approval|parked", re.I)


def classify(title: str, age_days: float, block_kind: str | None) -> str:
    if OPERATOR.search(title or ""):
        return "operator"
    if REVIEW.search(title or ""):
        return "review/dispatch"
    if EXTERNAL.search(title or ""):
        return "external/stale"
    if age_days >= 90:
        return "stale/archive"
    if GATED.search(title or "") or block_kind == "needs_input":
        return "operator review"
    return "operator review"


def action(bucket: str) -> str:
    return {
        "review/dispatch": "unblock + assign reviewer + dispatch after PR/branch check",
        "operator": "operator decision (do not auto-run)",
        "external/stale": "verify external state; archive if gone",
        "stale/archive": "archive after review (reversible)",
        "operator review": "manual review; keep blocked",
    }[bucket]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default=str(REPORT))
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    report_path = Path(args.report)
    if not report_path.exists() and LEGACY_REPORT.exists():
        report_path = LEGACY_REPORT
    report = json.loads(report_path.read_text())
    rows = []
    for item in report.get("reviews") or []:
        if item.get("bucket") != "needs_input":
            continue
        board, tid = item.get("board"), item.get("task_id")
        if str(board).startswith("plebeian"):
            continue
        db = KANBAN / board / "kanban.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            t = con.execute(
                "SELECT id,title,status,block_kind,assignee,priority,"
                "created_at,workspace_path FROM tasks WHERE id=?",
                (tid,)).fetchone()
            con.close()
        except Exception:
            t = None
        if not t:
            continue
        d = dict(t)
        age = round((time.time() - (d["created_at"] or time.time())) / 86400, 1)
        bucket = classify(d["title"] or "", age, d["block_kind"])
        rows.append({**d, "board": board, "age": age, "bucket": bucket,
                     "action": action(bucket)})

    rows.sort(key=lambda r: (r["bucket"], r["board"], -r["age"]))
    by_bucket = Counter(r["bucket"] for r in rows)
    by_board = defaultdict(Counter)
    for r in rows:
        by_board[r["board"]][r["bucket"]] += 1

    lines = [
        "# needs_input triage — 2026-10-26",
        "",
        "Read-only classification of the remaining `needs_input` cards after the",
        "Plebeian purge. No cards were changed by this report.",
        "",
        f"- Source: `{REPORT}`",
        f"- Total: **{len(rows)}**",
        "- Buckets: " + ", ".join(f"`{k}` {v}" for k, v in sorted(by_bucket.items())),
        "",
        "## Bucket summary",
        "",
        "| Bucket | Count | Action |",
        "|---|---:|---|",
    ]
    for k in sorted(by_bucket):
        lines.append(f"| {k} | {by_bucket[k]} | {action(k)} |")
    lines += ["", "## By board", "", "| Board | Total | Buckets |", "|---|---:|---|"]
    for b, c in sorted(by_board.items(), key=lambda kv: -sum(kv[1].values())):
        desc = ", ".join(f"{k} {v}" for k, v in sorted(c.items()))
        lines.append(f"| {b} | {sum(c.values())} | {desc} |")
    lines += ["", "## Cards", "",
              "| Board | Task | Status | Block kind | Assignee | Age | Bucket | Title |",
              "|---|---|---|---|---|---:|---|---|"]
    for r in rows:
        title = (r["title"] or "").replace("|", "/")[:110]
        lines.append(
            f"| {r['board']} | {r['id']} | {r['status']} | "
            f"{r['block_kind'] or '-'} | {r['assignee'] or '-'} | "
            f"{r['age']:.1f}d | {r['bucket']} | {title} |")
    OUT.write_text("\n".join(lines) + "\n")
    print(f"wrote {OUT} rows={len(rows)} buckets={dict(by_bucket)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
