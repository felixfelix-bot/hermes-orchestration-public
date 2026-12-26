#!/usr/bin/env python3
"""router_telemetry_export.py — append-only, secrets-free proxy telemetry.

The central proxy records ~1.1 GB of telemetry in SQLite (`zai_usage.db`,
`burn_attribution.db`, `api_burn.db`). Committing those binaries to git would
balloon the repo (a full new blob per commit; SQLite page churn defeats binary
deltas) and risks persisting key material. Instead this exports **append-only
JSONL**: each run appends only rows whose `rowid` is new, so every commit adds a
handful of lines and git deltas stay tiny.

Never writes secrets: key/token/password-like columns are dropped before export.
The raw DBs are preserved on the cold store, not in the repo.

Usage:
  router_telemetry_export.py [--db PATH] [--out DIR] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

# A column is secret-bearing if its name matches any of these.
_SECRET_RE = re.compile(
    r"(secret|token|password|passwd|passphrase|nsec|private[_-]?key|"
    r"api[_-]?key|apikey|authorization|credential|bearer)",
    re.IGNORECASE,
)

# Tables worth versioning (present-only). Deliberately EXCLUDES the high-volume,
# per-request/per-sample tables (`api_calls`, `provider_telemetry`,
# `price_observations`, `pressure_decisions`): those stay on the cold store as
# raw DBs. What is committed is the low-rate append-only history worth diffing:
# daily spend, key health, routing profit, and Kalman samples.
DEFAULT_TABLES = (
    "daily_spend", "key_health", "routing_profit", "kalman_samples",
)
DEFAULT_MAX_ROWS_PER_TABLE = 20000


def safe_columns(cols) -> list[str]:
    """Drop secret-bearing columns, preserving order."""
    return [c for c in cols if not _SECRET_RE.search(str(c))]


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "select name from sqlite_master where type='table'")]


def _seen_rowid(path: Path) -> int:
    """Largest `_rowid` already appended (0 when none/unreadable)."""
    if not path.exists():
        return 0
    last = 0
    try:
        # Read only the tail; the file is append-only and can grow.
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 8192))
            tail = fh.read().decode("utf-8", "replace").strip().splitlines()
        for line in reversed(tail):
            try:
                obj = json.loads(line)
            except Exception:
                continue
            last = int(obj.get("_rowid", 0) or 0)
            break
    except Exception:
        return 0
    return last


def export_table(conn: sqlite3.Connection, table: str, out_dir: Path,
                 max_rows: int = DEFAULT_MAX_ROWS_PER_TABLE) -> int:
    """Append new rows of `table` to `<out_dir>/<table>.jsonl`; return count.

    At most `max_rows` rows are appended per call (bounds a first export).
    """
    try:
        info = list(conn.execute(f"pragma table_info({table})"))
    except Exception:
        return 0
    if not info:
        return 0
    cols = safe_columns([r[1] for r in info])
    # Require a rowid cursor; WITHOUT ROWID tables have none and are skipped.
    try:
        conn.execute(f"select rowid from {table} limit 1")
    except sqlite3.OperationalError:
        return 0
    path = out_dir / f"{table}.jsonl"
    seen = _seen_rowid(path)
    sel = ", ".join(["rowid", *(f'"{c}"' for c in cols)]) if cols else "rowid"
    rows = list(conn.execute(
        f"select {sel} from {table} where rowid > ? order by rowid limit ?",
        (seen, int(max_rows))))
    if not rows:
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        for r in rows:
            rid = int(r[0])
            rec = {"_table": table, "_rowid": rid}
            for i, c in enumerate(cols):
                rec[c] = r[i + 1]
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    return len(rows)


def export_db(db: str | os.PathLike, out_dir: str | os.PathLike,
              tables=None) -> dict:
    """Export the whitelisted tables of `db` → `out_dir`. Returns {table: n}.

    Only tables in `tables` (default DEFAULT_TABLES) are exported; high-volume
    tables are intentionally omitted and preserved as raw DBs on the cold store.
    """
    db = Path(db)
    out_dir = Path(out_dir)
    if not db.exists():
        return {}
    res: dict[str, int] = {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except Exception:
        return {}
    try:
        present = set(_tables(conn))
        wanted = list(tables) if tables else list(DEFAULT_TABLES)
        for t in wanted:
            if t not in present:
                continue
            try:
                n = export_table(conn, t, out_dir)
            except Exception:
                n = 0
            if n:
                res[t] = n
    finally:
        conn.close()
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=os.path.expanduser(
        "~/.hermes/bot/zai_usage.db"))
    ap.add_argument("--out", default=None,
                    help="output dir (default: <repo>/state/router/telemetry)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    repo = Path(__file__).resolve().parents[2]
    out = Path(args.out) if args.out else repo / "state" / "router" / "telemetry"
    res = export_db(args.db, out)
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        total = sum(res.values())
        print(f"router_telemetry_export: appended {total} row(s) across "
              f"{len(res)} table(s) -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
