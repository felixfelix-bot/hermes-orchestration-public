#!/usr/bin/env python3
"""reclassify_low_conf.py — replace low-confidence Kev labels with the
deterministic classifier for active cards.

The classifier cache stores ``task_class`` even when the label is
``kev_low_conf`` (confidence 0.55-0.7). The model policy now falls back at
decision time, but a stale low-confidence row can still mislead other readers.
This rewrites the row for active tasks using ``task_capabilities.classify_task``.

Usage:
  reclassify_low_conf.py [--apply] [--limit N] [--all-boards] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
CACHE = HERMES / "bot" / "classifications.db"
BOARDS = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
LOG = HERMES / "bot" / "reclassify_low_conf.jsonl"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine" / "src"))
sys.path.insert(0, str(HERMES / "engine" / "src"))
try:
    import task_capabilities as tc  # type: ignore
except Exception:
    tc = None

TERMINAL = ("done", "archived")


def _boards(all_boards: bool) -> list[str]:
    if all_boards:
        return sorted(p.parent.name for p in BOARDS.glob("*/kanban.db"))
    try:
        return [str(b) for b in (json.loads(POLICY.read_text()).get("boards") or [])]
    except Exception:
        return sorted(p.parent.name for p in BOARDS.glob("*/kanban.db"))


def _task(db: Path, tid: str) -> dict | None:
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        r = c.execute("select id,title,body,status from tasks where id=?",
                      (tid,)).fetchone()
        c.close()
        return dict(r) if r else None
    except Exception:
        return None


def _log(rec: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def run(apply: bool = False, limit: int = 0, all_boards: bool = False) -> dict:
    if tc is None:
        return {"error": "task_capabilities unavailable"}
    boards = _boards(all_boards)
    cache = sqlite3.connect(str(CACHE))
    cache.row_factory = sqlite3.Row
    rows = cache.execute(
        "select board,task_id,content_hash,task_class,confidence "
        "from task_classifications "
        "where status='ok' and (classifier like '%low_conf%' "
        "or confidence < 0.6)").fetchall()
    changed = skipped = 0
    seen = 0
    for r in rows:
        if r["board"] not in boards:
            continue
        if limit and seen >= limit:
            break
        seen += 1
        task = _task(BOARDS / r["board"] / "kanban.db", r["task_id"])
        if not task or task.get("status") in TERMINAL:
            skipped += 1
            continue
        det = tc.classify_task(task.get("title") or "", task.get("body") or "")
        if not det or not det.get("task_class"):
            skipped += 1
            continue
        if apply:
            cache.execute(
                "UPDATE task_classifications SET task_class=?, risk=?, "
                "axes_json=?, review_required=?, confidence=?, "
                "classifier='deterministic_reclass', classified_at=? "
                "WHERE board=? AND task_id=? AND content_hash=?",
                (det["task_class"], det.get("risk"),
                 json.dumps(det.get("axes") or {}, sort_keys=True),
                 int(bool(det.get("review_required"))),
                 float(det.get("confidence") or 0.0), time.time(),
                 r["board"], r["task_id"], r["content_hash"]))
        changed += 1
        _log({"ts": time.time(), "board": r["board"], "task": r["task_id"],
              "old": r["task_class"], "new": det["task_class"],
              "apply": bool(apply)})
    if apply:
        cache.commit()
    cache.close()
    return {"seen": seen, "changed": changed, "skipped": skipped,
            "apply": bool(apply)}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--all-boards", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out = run(apply=args.apply, limit=max(0, args.limit),
              all_boards=args.all_boards)
    print(json.dumps(out, indent=1) if args.json else out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
