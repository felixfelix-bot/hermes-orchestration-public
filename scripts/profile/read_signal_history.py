#!/usr/bin/env python3
"""read_signal_history.py — Recover conversation context from the group buffer DB.

Reads the most recent Signal messages for a group, bounded by a character
budget (not time window), so dormant chats resumed after weeks still get
full context recovery. Filters out noise (acknowledgments, status pings,
very short messages) to maximize useful context per token.

Usage:
    python3 read_signal_history.py --group GROUP_ID
    python3 read_signal_history.py --group GROUP_ID --max-chars 48000
    python3 read_signal_history.py --group GROUP_ID --max-messages 100
    python3 read_signal_history.py --group GROUP_ID --no-filter   # include noise
    python3 read_signal_history.py --list           # list groups with message counts

Output:
    Formatted conversation history (chronological order) + summary block.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path.home() / ".hermes" / "profiles" / "manager" / "state" / "group_buffer.db"

DEFAULT_MAX_CHARS = 48000      # ~12k tokens — enough for 100 substantive messages
DEFAULT_MAX_MESSAGES = 100

NOISE_MIN_LEN = 15             # Messages shorter than this (after stripping) are noise

NOISE_PATTERNS = [
    re.compile(r"^\W*$"),                                    # only punctuation/emoji
    re.compile(r"^(ok|okay|cool|nice|great|thanks|thank you|yes|no|yep|nope|got it|noted|ack|acknowledged|will do|sounds good|perfect|awesome|great job|nice work)\W*$", re.I),
    re.compile(r"^\W*(👍|✅|❤️|😂|🤔|🎉|🔥|💪|🙌|👏|💯|✓|❌|⚠️|✅)\W*$"),  # emoji-only
    re.compile(r"^[⏳✅⚠️🔄❌🟡🟢🔴]"),                           # Hermes status line prefixes
    re.compile(r"^Working —", re.I),                          # "Working — 3 min..."
    re.compile(r"^Queued for", re.I),                        # "Queued for the next turn..."
    re.compile(r"^\d+\s*(passed|failed|skipped)", re.I),      # test output fragments
]

STOPWORDS = frozenset(
    "the a an and or but in on at to for of is it this that was were "
    "are be been being have has had do does did will would could should "
    "may might must can i you he she we they them his her its their my "
    "your our not no yes if then else when where what who whom which "
    "just like so get got im dont cant ive thats theres here there "
    "please thanks ok okay cool great nice good bad right wrong "
    "up down out about into over under again further once "
    "me him us am as also been just being have has had having "
    "do does did doing would should could ought i'm you're it's "
    "that's there's here's what's let's don't can't won't "
    "1 2 3 4 5 6 7 8 9 0 10 20 50 100 yeah yep nope uh hmm wow lol"
    .split()
)


def is_noise(text: str) -> bool:
    """Check if a message is noise (acknowledgment, status ping, very short)."""
    stripped = text.strip()
    if len(stripped) < NOISE_MIN_LEN:
        return True
    for pat in NOISE_PATTERNS:
        if pat.search(stripped):
            return True
    return False


def list_groups(db: Path) -> None:
    """List all groups with message counts and date ranges."""
    if not db.exists():
        print(f"Group buffer DB not found at {db}")
        return
    conn = sqlite3.connect(str(db))
    rows = conn.execute(
        "SELECT group_id, COUNT(*) as cnt, "
        "datetime(MIN(timestamp), 'unixepoch', 'localtime') as first, "
        "datetime(MAX(timestamp), 'unixepoch', 'localtime') as last "
        "FROM group_messages GROUP BY group_id ORDER BY cnt DESC"
    ).fetchall()
    conn.close()
    if not rows:
        print("No messages in group buffer.")
        return
    print(f"{'Group ID':<50} {'Count':>5}  {'First message':<22} {'Last message':<22}")
    print("-" * 102)
    for gid, cnt, first, last in rows:
        print(f"{gid:<50} {cnt:>5}  {first:<22} {last:<22}")


def read_history(
    db: Path,
    group_id: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    max_messages: int = DEFAULT_MAX_MESSAGES,
    filter_noise: bool = True,
) -> tuple[list[dict], int, int]:
    """Read messages newest-first, stop at char/message budget.

    Returns (chronological messages, total_scanned, noise_filtered).
    """
    if not db.exists():
        return [], 0, 0

    conn = sqlite3.connect(str(db))
    rows = conn.execute(
        "SELECT timestamp, sender_hash, message_text "
        "FROM group_messages WHERE group_id = ? "
        "ORDER BY timestamp DESC",
        (group_id,),
    ).fetchall()
    conn.close()

    accumulated = []
    total_chars = 0
    total_scanned = 0
    noise_filtered = 0

    for ts, sender, text in rows:
        total_scanned += 1
        text = text or ""

        if filter_noise and is_noise(text):
            noise_filtered += 1
            continue

        msg_chars = len(text)
        if total_chars + msg_chars > max_chars and accumulated:
            break
        if len(accumulated) >= max_messages:
            break

        accumulated.append({
            "timestamp": ts,
            "sender": sender or "unknown",
            "text": text,
        })
        total_chars += msg_chars

    accumulated.reverse()  # chronological order
    return accumulated, total_scanned, noise_filtered


def format_messages(messages: list[dict]) -> str:
    """Format messages as readable conversation."""
    lines = []
    for msg in messages:
        dt = datetime.fromtimestamp(msg["timestamp"], tz=timezone.utc).astimezone()
        time_str = dt.strftime("%b %d, %H:%M")
        sender = msg["sender"][:12]
        text = msg["text"].strip()
        if not text:
            text = "(empty/media)"
        lines.append(f"[{time_str}] {sender}: {text}")
    return "\n".join(lines)


def summarize(messages: list[dict], total_scanned: int, noise_filtered: int) -> str:
    """Generate a brief summary of the conversation."""
    if not messages:
        return "No messages found."

    first_dt = datetime.fromtimestamp(messages[0]["timestamp"], tz=timezone.utc).astimezone()
    last_dt = datetime.fromtimestamp(messages[-1]["timestamp"], tz=timezone.utc).astimezone()

    senders = Counter(msg["sender"][:12] for msg in messages)

    words = []
    for msg in messages:
        words.extend(
            w.strip(".,!?;:'\"()[]{}@#$%^&*+=/\\|<>~`")
            .lower()
            for w in (msg["text"] or "").split()
        )
    keywords = Counter(w for w in words if len(w) > 3 and w not in STOPWORDS)

    total_chars = sum(len(msg["text"] or "") for msg in messages)

    lines = [
        f"Messages shown: {len(messages)} (of {total_scanned} in buffer",
    ]
    if noise_filtered > 0:
        lines[0] += f", {noise_filtered} filtered as noise"
    lines[0] += ")"

    lines.extend([
        f"Time span: {first_dt.strftime('%b %d %H:%M')} → {last_dt.strftime('%b %d %H:%M')}",
        f"Characters: {total_chars}",
        f"Senders: {', '.join(f'{s}({c})' for s, c in senders.most_common(5))}",
        f"Top keywords: {', '.join(k for k, _ in keywords.most_common(15))}",
    ])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description="Read Signal group message history for context recovery"
    )
    parser.add_argument("--group", "-g", help="Group ID to read messages from")
    parser.add_argument(
        "--max-chars", type=int, default=DEFAULT_MAX_CHARS,
        help=f"Max characters of useful messages to read (default: {DEFAULT_MAX_CHARS})"
    )
    parser.add_argument(
        "--max-messages", type=int, default=DEFAULT_MAX_MESSAGES,
        help=f"Max useful messages to read (default: {DEFAULT_MAX_MESSAGES})"
    )
    parser.add_argument(
        "--no-filter", action="store_true",
        help="Include noise messages (acknowledgments, status pings, very short messages)"
    )
    parser.add_argument("--list", "-l", action="store_true", help="List groups with message counts")
    parser.add_argument("--db", default=str(DB_PATH), help=f"Path to group_buffer.db (default: {DB_PATH})")
    args = parser.parse_args()

    db = Path(args.db)

    if args.list:
        list_groups(db)
        return

    if not args.group:
        parser.error("--group is required (or use --list to see available groups)")

    messages, total_scanned, noise_filtered = read_history(
        db, args.group, args.max_chars, args.max_messages,
        filter_noise=not args.no_filter,
    )

    if not messages:
        print(f"No messages found for group {args.group}")
        print("The group buffer may not have any messages for this group yet.")
        print("Use --list to see available groups.")
        return

    print("=" * 72)
    print("RECOVERED SIGNAL MESSAGE HISTORY")
    print("=" * 72)
    print()
    print("--- Summary ---")
    print(summarize(messages, total_scanned, noise_filtered))
    print()
    print("--- Conversation (chronological) ---")
    print()
    print(format_messages(messages))
    print()
    print("=" * 72)


if __name__ == "__main__":
    main()
