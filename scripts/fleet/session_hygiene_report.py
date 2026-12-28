#!/usr/bin/env python3
"""session_hygiene_report.py — flag long-lived Hermes sessions (WS4).

Scans every profile's ``state.db`` read-only and reports sessions that are
likely to compact constantly / lose plans:

  * message count above a ceiling,
  * session age above a ceiling,
  * input tokens above a ceiling,
  * a recorded compression failure or ineffective-compression streak.

It does not delete, reset, or compact anything. The report is an async
observability artifact; a human (or the operator digest) decides to start a
fresh session and write ``session-notes.md``.

Usage:
  session_hygiene_report.py [--json] [--out PATH] [--fail-on-flagged]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_PROFILES = Path.home() / ".hermes" / "profiles"
DEFAULT_CONFIG = Path.home() / ".hermes" / "bot" / "session_hygiene.yaml"


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path or os.environ.get("HERMES_SESSION_HYGIENE_CONFIG",
                                    DEFAULT_CONFIG)).expanduser()
    if not p.exists():
        return {}
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    out: dict = {}
    for line in p.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip().strip('"').strip("'")
        try:
            out[k.strip()] = float(v) if "." in v else int(v)
        except ValueError:
            out[k.strip()] = v
    return out


def _cols(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except Exception:
        return set()


def _ts(value) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if v > 1e12:  # milliseconds
        v /= 1000.0
    return v


def scan_db(db: Path, *, max_messages: int = 300, max_age_days: float = 2.0,
            max_input_tokens: int = 200_000,
            now: float | None = None) -> list[dict]:
    now = float(now if now is not None else time.time())
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
    except Exception:
        return []
    try:
        cols = _cols(con, "sessions")
        if not cols:
            return []
        def col(name: str) -> str:
            return name if name in cols else f"NULL AS {name}"
        select = ", ".join(col(c) for c in (
            "id", "session_key", "display_name", "title", "started_at",
            "last_activity_at", "message_count", "input_tokens", "output_tokens",
            "compression_ineffective_count", "compression_failure_error",
            "archived"))
        rows = con.execute(f"SELECT {select} FROM sessions").fetchall()
    except Exception:
        return []
    finally:
        con.close()

    out = []
    for r in rows:
        if r["archived"]:
            continue
        started = _ts(r["started_at"]) or _ts(r["last_activity_at"])
        age_days = ((now - started) / 86400.0) if started else None
        messages = int(r["message_count"] or 0)
        tokens = int(r["input_tokens"] or 0)
        reasons = []
        if messages > max_messages:
            reasons.append(f"messages {messages}>{max_messages}")
        if age_days is not None and age_days > max_age_days:
            reasons.append(f"age {age_days:.1f}d>{max_age_days:g}d")
        if tokens > max_input_tokens:
            reasons.append(f"input_tokens {tokens}>{max_input_tokens}")
        if int(r["compression_ineffective_count"] or 0) > 0:
            reasons.append(f"compression_ineffective={r['compression_ineffective_count']}")
        if r["compression_failure_error"]:
            reasons.append("compression_failure_error")
        if not reasons:
            continue
        out.append({
            "profile": db.parent.name,
            "session_id": r["id"],
            "session_key": r["session_key"],
            "title": r["title"] or r["display_name"],
            "messages": messages,
            "age_days": round(age_days, 2) if age_days is not None else None,
            "input_tokens": tokens,
            "reasons": reasons,
        })
    out.sort(key=lambda x: (-x["messages"], x["profile"], str(x["session_id"])))
    return out


def scan(profiles_dir: str | os.PathLike | None = None, **kwargs) -> dict:
    root = Path(profiles_dir or DEFAULT_PROFILES).expanduser()
    flagged: list[dict] = []
    scanned = 0
    errors = []
    if not root.exists():
        return {"profiles_dir": str(root), "scanned": 0, "flagged": [],
                "errors": ["profiles dir missing"]}
    for db in sorted(root.glob("*/state.db")):
        scanned += 1
        try:
            flagged.extend(scan_db(db, **kwargs))
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{db}: {exc}")
    return {"profiles_dir": str(root), "scanned": scanned,
            "flagged": flagged, "errors": errors,
            "flagged_count": len(flagged)}


def _main(argv: list[str]) -> int:
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Hermes session hygiene report")
    ap.add_argument("--profiles-dir", default=str(DEFAULT_PROFILES))
    ap.add_argument("--max-messages", type=int, default=None)
    ap.add_argument("--max-age-days", type=float, default=None)
    ap.add_argument("--max-input-tokens", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--fail-on-flagged", action="store_true")
    args = ap.parse_args(argv)

    max_messages = int(args.max_messages if args.max_messages is not None
                       else cfg.get("max_messages", 300))
    max_age_days = float(args.max_age_days if args.max_age_days is not None
                         else cfg.get("max_age_days", 2))
    max_input_tokens = int(args.max_input_tokens if args.max_input_tokens is not None
                           else cfg.get("max_input_tokens", 200_000))
    report = scan(args.profiles_dir, max_messages=max_messages,
                  max_age_days=max_age_days,
                  max_input_tokens=max_input_tokens)
    report["thresholds"] = {
        "max_messages": max_messages, "max_age_days": max_age_days,
        "max_input_tokens": max_input_tokens,
    }
    report["ts"] = int(time.time())
    if args.out:
        p = Path(args.out).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, indent=1))
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(f"scanned_profiles={report['scanned']} "
              f"flagged_sessions={report['flagged_count']}")
        for row in report["flagged"]:
            print(f"  {row['profile']}/{row['session_id']} "
                  f"msgs={row['messages']} age={row['age_days']}d "
                  f"tokens={row['input_tokens']} :: {', '.join(row['reasons'])}")
        for err in report["errors"]:
            print(f"  ERROR {err}")
    return 2 if (args.fail_on_flagged and report["flagged_count"]) else 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
