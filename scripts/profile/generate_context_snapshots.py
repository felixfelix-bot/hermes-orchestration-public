#!/usr/bin/env python3
"""generate_context_snapshots.py — Generate context snapshots for all Signal groups.

Reads group_buffer.db and writes a compact markdown snapshot for every group
that has messages. Snapshots survive state.db corruption and enable instant
context recovery on gateway restart.

Output: ~/.hermes/profiles/manager/state/context-snapshots/{group_id}.md

Run via cron every 30 minutes. Zero token cost — pure SQLite + text processing.

Usage:
    python3 generate_context_snapshots.py
    python3 generate_context_snapshots.py --group GROUP_ID  # single group
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HOME = Path.home()
DB_PATH = HOME / ".hermes" / "profiles" / "manager" / "state" / "group_buffer.db"
SNAPSHOT_DIR = HOME / ".hermes" / "profiles" / "manager" / "state" / "context-snapshots"
MAX_MESSAGES = 10
MAX_CHARS_PER_MSG = 300

STOPWORDS = frozenset(
    "the a an and or but in on at to for of is it this that was were "
    "are be been being have has had do does did will would could should "
    "may might must can i you he she we they them his her its their my "
    "your our not no yes if then else when where what who whom which "
    "just like so get got im dont cant ive thats theres here there "
    "please thanks ok okay cool great nice good bad right wrong "
    "up down out about into over under again further once "
    "me him us am as also been just being have has had having "
    "do does did doing would should could ought "
    "yeah yep nope uh hmm wow lol "
    "http https www com org net "
    "1 2 3 4 5 6 7 8 9 0 10 20 50 100"
    .split()
)

NOISE_PATTERNS = [
    re.compile(r"^\W*$"),
    re.compile(r"^(ok|okay|cool|nice|great|thanks|thank you|yes|no|yep|nope|got it|noted|ack|will do|sounds good|perfect|awesome)\W*$", re.I),
    re.compile(r"^[⏳✅⚠️🔄❌🟡🟢🔴]"),
    re.compile(r"^Working —", re.I),
    re.compile(r"^Queued for", re.I),
]

MIN_MSG_LEN = 15


def is_noise(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < MIN_MSG_LEN:
        return True
    for pat in NOISE_PATTERNS:
        if pat.search(stripped):
            return True
    return False


def extract_keywords(messages: list[dict], top_n: int = 15) -> list[str]:
    words = []
    for msg in messages:
        for w in (msg["text"] or "").split():
            w = w.strip(".,!?;:'\"()[]{}@#$%^&*+=/\\|<>~`").lower()
            if len(w) > 3 and w not in STOPWORDS and not w.isdigit():
                words.append(w)
    return [kw for kw, _ in Counter(words).most_common(top_n)]


def find_open_questions(messages: list[dict]) -> list[str]:
    questions = []
    for msg in messages:
        text = msg["text"].strip()
        if "?" in text and len(text) > 20:
            snippet = text[:120].replace("\n", " ")
            questions.append(f"- {snippet}")
    return questions[-5:]


def format_timestamp(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
    return dt.strftime("%b %d, %H:%M")


def format_sender(sender_hash: str) -> str:
    if sender_hash == "felix" or "felix" in sender_hash.lower():
        return "felix"
    return sender_hash[:12] if sender_hash else "unknown"


def generate_snapshot(group_id: str, messages: list[dict]) -> str:
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")

    first_ts = messages[0]["timestamp"] if messages else 0
    last_ts = messages[-1]["timestamp"] if messages else 0
    first_str = format_timestamp(first_ts) if first_ts else "N/A"
    last_str = format_timestamp(last_ts) if last_ts else "N/A"

    keywords = extract_keywords(messages)
    questions = find_open_questions(messages)

    lines = [
        f"# Context Snapshot — {group_id[:16]}",
        f"Generated: {now} | Messages shown: {len(messages)} | Span: {first_str} → {last_str}",
        "",
        "## Recent conversation",
    ]

    for msg in messages:
        sender = format_sender(msg["sender"])
        ts = format_timestamp(msg["timestamp"])
        text = msg["text"].strip().replace("\n", " ")[:MAX_CHARS_PER_MSG]
        if not text:
            continue
        lines.append(f"[{ts}] {sender}: {text}")

    lines.append("")
    lines.append("## Keywords")
    lines.append(", ".join(keywords) if keywords else "(none)")

    if questions:
        lines.append("")
        lines.append("## Open questions / pending items")
        lines.extend(questions)

    lines.append("")
    return "\n".join(lines)


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Generate context snapshots for all Signal groups")
    parser.add_argument("--group", "-g", help="Generate snapshot for a single group ID")
    parser.add_argument("--db", default=str(DB_PATH), help=f"Path to group_buffer.db (default: {DB_PATH})")
    parser.add_argument("--output-dir", default=str(SNAPSHOT_DIR), help=f"Output directory (default: {SNAPSHOT_DIR})")
    args = parser.parse_args()

    db = Path(args.db)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not db.exists():
        print(f"Buffer DB not found: {db}")
        return

    conn = sqlite3.connect(str(db))

    if args.group:
        group_ids = [args.group]
    else:
        group_ids = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT group_id FROM group_messages ORDER BY group_id"
            ).fetchall()
        ]

    if not group_ids:
        print("No groups with messages found.")
        conn.close()
        return

    generated = 0
    for gid in group_ids:
        rows = conn.execute(
            "SELECT timestamp, sender_hash, message_text "
            "FROM group_messages WHERE group_id = ? "
            "ORDER BY timestamp DESC",
            (gid,),
        ).fetchall()

        # Filter noise, take last N substantive messages
        substantive = []
        for ts, sender, text in rows:
            text = text or ""
            if is_noise(text):
                continue
            substantive.append({"timestamp": ts, "sender": sender or "unknown", "text": text})
            if len(substantive) >= MAX_MESSAGES:
                break

        substantive.reverse()  # chronological order

        if not substantive:
            continue

        snapshot = generate_snapshot(gid, substantive)

        # Sanitize group_id for filename (remove / and =)
        safe_gid = gid.replace("/", "_").replace("=", "").replace("+", "p")
        out_file = out_dir / f"{safe_gid}.md"
        out_file.write_text(snapshot)

        generated += 1
        print(f"  ✓ {safe_gid}.md ({len(substantive)} messages)")

    conn.close()
    print(f"\nGenerated {generated} snapshot(s) in {out_dir}")


if __name__ == "__main__":
    main()
