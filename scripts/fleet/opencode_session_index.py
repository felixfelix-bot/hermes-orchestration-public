#!/usr/bin/env python3
"""opencode_session_index.py — sanitized read-only index of local sessions.

Reads ~/.local/share/opencode/opencode.db read-only and writes a small JSON
index at ~/.local/share/opencode/session-index/sessions.json. Other fleet
nodes query that standard path over FIPS SSH on demand.

The index contains ONLY metadata (ids, titles, directories, timestamps, token/
cost counters, message counts). It never exports message/part content, tool
output, environment variables, or credentials.

Usage:
  opencode_session_index.py [--db PATH] [--out PATH] [--node NAME] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import sys
import time
from pathlib import Path

ALLOWED_COLUMNS = (
    "id",
    "project_id",
    "parent_id",
    "title",
    "directory",
    "time_created",
    "time_updated",
    "time_archived",
    "tokens_input",
    "tokens_output",
    "tokens_reasoning",
    "tokens_cache_read",
    "tokens_cache_write",
    "cost",
    "model",
    "agent",
)


def default_db() -> Path:
    return Path.home() / ".local/share/opencode/opencode.db"


def default_out() -> Path:
    return Path.home() / ".local/share/opencode/session-index/sessions.json"


def _connect_ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)


def read_index(db: Path, *, node: str, max_sessions: int = 1000,
               now: float | None = None) -> dict:
    """Build the sanitized index dict from an opencode DB (read-only)."""
    out = {
        "schema": 1,
        "node": node,
        "hostname": socket.gethostname(),
        "db_present": False,
        "db_path": str(db),
        "indexed_at": int(now if now is not None else time.time()),
        "sessions": [],
    }
    if not db.is_file():
        return out
    out["db_present"] = True
    try:
        con = _connect_ro(db)
    except sqlite3.Error:
        return out
    try:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "session" not in tables:
            return out
        cols = {
            row[1] for row in con.execute("PRAGMA table_info(session)")
        }
        selected = [c for c in ALLOWED_COLUMNS if c in cols]
        if "id" not in selected:
            return out
        order = "time_updated DESC" if "time_updated" in cols else "id"
        rows = con.execute(
            f"SELECT {', '.join(selected)} FROM session ORDER BY {order} LIMIT ?",
            (int(max_sessions),),
        ).fetchall()
        msg_counts: dict[str, int] = {}
        if "message" in tables:
            msg_cols = {
                row[1] for row in con.execute("PRAGMA table_info(message)")
            }
            sid_col = "session_id" if "session_id" in msg_cols else None
            if sid_col:
                try:
                    for sid, count in con.execute(
                        f"SELECT {sid_col}, COUNT(*) FROM message GROUP BY {sid_col}"
                    ):
                        if sid is not None:
                            msg_counts[str(sid)] = int(count)
                except sqlite3.Error:
                    msg_counts = {}
        sessions = []
        for row in rows:
            rec = dict(zip(selected, row))
            sid = str(rec.get("id")) if rec.get("id") is not None else None
            if not sid:
                continue
            sessions.append(
                {
                    "id": sid,
                    "node": node,
                    "parent_id": rec.get("parent_id"),
                    "title": rec.get("title") or "",
                    "directory": rec.get("directory") or "",
                    "time_created": rec.get("time_created"),
                    "time_updated": rec.get("time_updated"),
                    "time_archived": rec.get("time_archived"),
                    "message_count": msg_counts.get(sid),
                    "tokens_input": rec.get("tokens_input") or 0,
                    "tokens_output": rec.get("tokens_output") or 0,
                    "cost": rec.get("cost") or 0,
                    "model": rec.get("model"),
                    "agent": rec.get("agent"),
                    "archived": rec.get("time_archived") is not None,
                }
            )
        out["sessions"] = sessions
    except sqlite3.Error as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            con.close()
        except Exception:
            pass
    return out


def write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(default_db()))
    ap.add_argument("--out", default=str(default_out()))
    ap.add_argument("--node", default=os.environ.get("FLEET_NODE") or socket.gethostname())
    ap.add_argument("--max-sessions", type=int, default=1000)
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 when the opencode DB is missing")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    index = read_index(
        Path(args.db).expanduser(),
        node=args.node,
        max_sessions=args.max_sessions,
    )
    write_atomic(Path(args.out).expanduser(), index)
    if args.json:
        print(json.dumps(index, indent=2, sort_keys=True))
    else:
        print(
            f"[opencode-session-index] node={index['node']} "
            f"db_present={index['db_present']} sessions={len(index['sessions'])} "
            f"out={args.out}"
        )
    if args.strict and not index["db_present"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
