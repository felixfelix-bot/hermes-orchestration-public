#!/usr/bin/env python3
"""stale_provenance.py — source provenance for generated cards.

The stale guard needs to know *why* a card exists and when its source last
changed. The kanban schema is generic, so provenance lives in a small sidecar
keyed by ``board/task`` instead of changing the upstream DB.

Usage:
  stale_provenance.py get --board B --task t_123
  stale_provenance.py record --board B --task t_123 --source owner/repo#12 \
      --state open --last-external-activity 1790000000 --type review
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
PATH = Path(os.environ.get("STALE_PROVENANCE",
                           HERMES / "bot" / "stale_provenance.json"))


def _epoch(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _load() -> dict:
    try:
        data = json.loads(PATH.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(PATH.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, PATH)


def key(board: str, task_id: str) -> str:
    return f"{board}/{task_id}"


def get(board: str, task_id: str) -> dict:
    return dict(_load().get(key(board, task_id)) or {})


def record(board: str, task_id: str, *, source: str = "",
           source_state: str = "open", source_type: str = "",
           source_last_external_activity=None, approved_until=None,
           note: str = "") -> dict:
    """Create/update provenance for one card. Returns the stored record."""
    if not board or not task_id:
        raise ValueError("board and task_id are required")
    data = _load()
    k = key(board, task_id)
    rec = dict(data.get(k) or {})
    rec.update({
        "board": board,
        "task_id": task_id,
        "source": source or rec.get("source", ""),
        "source_state": (source_state or rec.get("source_state") or "open").lower(),
        "source_type": source_type or rec.get("source_type", ""),
        "updated_at": time.time(),
    })
    ts = _epoch(source_last_external_activity)
    if ts is not None:
        rec["source_last_external_activity"] = ts
    if approved_until is not None:
        rec["approved_until"] = float(approved_until)
    if note:
        rec["note"] = note
    data[k] = rec
    _save(data)
    return rec


def remove(board: str, task_id: str) -> bool:
    data = _load()
    k = key(board, task_id)
    if k not in data:
        return False
    data.pop(k, None)
    _save(data)
    return True


def all_records() -> dict:
    return _load()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get")
    g.add_argument("--board", required=True)
    g.add_argument("--task", required=True)
    g.add_argument("--json", action="store_true")
    r = sub.add_parser("record")
    r.add_argument("--board", required=True)
    r.add_argument("--task", required=True)
    r.add_argument("--source", default="")
    r.add_argument("--state", default="open")
    r.add_argument("--type", dest="source_type", default="")
    r.add_argument("--last-external-activity", default=None)
    r.add_argument("--approved-until", default=None)
    r.add_argument("--note", default="")
    r.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "get":
        rec = get(args.board, args.task)
        print(json.dumps(rec, indent=1, sort_keys=True) if args.json else
              (rec.get("source") or "-"))
        return 0 if rec else 1
    rec = record(args.board, args.task, source=args.source,
                 source_state=args.state, source_type=args.source_type,
                 source_last_external_activity=args.last_external_activity,
                 approved_until=args.approved_until,
                 note=args.note)
    print(json.dumps(rec, indent=1, sort_keys=True) if args.json else
          f"recorded {args.board}/{args.task} -> {rec.get('source')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
