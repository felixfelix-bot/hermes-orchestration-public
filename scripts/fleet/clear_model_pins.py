#!/usr/bin/env python3
"""clear_model_pins — remove manual model overrides from ACTIVE cards.

The policy owns active models now. This clears `model_override` on ready,
blocked, todo, triage and running cards, writes an audit row per change, and
leaves done/archived/cancelled history untouched.

Usage:
  clear_model_pins.py                 # dry-run
  clear_model_pins.py --apply         # clear
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
BOARDS = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
AUDIT = BOT / "model_pin_cleanup_audit.jsonl"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))
ACTIVE = ("ready", "blocked", "todo", "triage", "running")


def _boards() -> list[str]:
    try:
        return [str(b) for b in (json.loads(POLICY.read_text()).get("boards") or [])]
    except Exception:
        return []


def _audit(rec: dict) -> None:
    try:
        with AUDIT.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
    except Exception:
        pass


def _clear(board: str, task_id: str) -> None:
    proc = subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, "set-model", task_id, "none"],
        capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(
            f"set-model none {board}/{task_id} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:300]}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    results = []
    for board in _boards():
        db = BOARDS / board / "kanban.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            q = ",".join("?" for _ in ACTIVE)
            rows = con.execute(
                f"SELECT id, status, model_override FROM tasks "
                f"WHERE status IN ({q}) AND model_override IS NOT NULL "
                f"AND model_override != ''", ACTIVE).fetchall()
            con.close()
        except Exception:
            continue
        for row in rows:
            rec = {"ts": time.time(), "board": board, "task_id": row["id"],
                   "status": row["status"], "old_model": row["model_override"],
                   "action": "would-clear"}
            if args.apply:
                try:
                    _clear(board, row["id"])
                    rec["action"] = "cleared"
                except Exception as exc:
                    rec["action"] = "error"
                    rec["error"] = str(exc)[:300]
                _audit(rec)
            results.append(rec)
    if args.json:
        print(json.dumps(results, indent=1))
    else:
        for r in results:
            print(f"{r['action']:12s} {r['board']}/{r['task_id']} "
                  f"{r['status']} {r.get('old_model')}")
    print(f"total={len(results)} cleared={sum(1 for r in results if r['action'] in ('cleared','would-clear'))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
