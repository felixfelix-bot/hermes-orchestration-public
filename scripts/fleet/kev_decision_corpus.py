#!/usr/bin/env python3
"""Build a deduplicated decision corpus for backend benchmarking.

Reads the historical Kev routing log, keeps the latest decision per
(board, task, content_hash), reconstructs the decision state, and writes
state/fleet/kev_decision_corpus.jsonl. Read-only: no model calls, no board
writes.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
ROUTING = BOT / "kev_routing.jsonl"
KANBAN = HERMES / "kanban" / "boards"
OUT = HERMES / "state" / "fleet" / "kev_decision_corpus.jsonl"

sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "engine" / "src"))

import kev_model_policy as kp  # noqa: E402


def _latest() -> list[dict]:
    latest: dict[str, dict] = {}
    if not ROUTING.exists():
        return []
    for line in ROUTING.read_text().splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("kind") != "model" or not d.get("candidate_details"):
            continue
        key = f"{d.get('board')}/{d.get('task_id')}/{d.get('card_content_hash')}"
        latest[key] = d
    return list(latest.values())


def _card(board: str, task_id: str) -> dict:
    db = KANBAN / str(board) / "kanban.db"
    if not db.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT id,title,body,status,priority,urgency FROM tasks "
            "WHERE id=?", (task_id,)).fetchone()
        con.close()
        return dict(row) if row else {}
    except Exception:
        return {}


def _candidates(rec: dict) -> list[dict]:
    out = []
    for c in rec.get("candidate_details") or []:
        if not c.get("model"):
            continue
        d = dict(c)
        d["band"] = d.get("band") or rec.get("band")
        out.append(d)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    rows = []
    for rec in _latest():
        card = _card(rec.get("board"), rec.get("task_id"))
        cands = _candidates(rec)
        if not cands:
            continue
        band_info = {
            "band": rec.get("band"),
            "requested_band": rec.get("requested_band"),
            "source": rec.get("band_source"),
        }
        row = {
            "board": rec.get("board"),
            "task_id": rec.get("task_id"),
            "title": card.get("title") or "",
            "body": card.get("body") or "",
            "task_class": rec.get("task_class"),
            "priority": rec.get("priority"),
            "raw_priority": card.get("priority"),
            "urgency": card.get("urgency"),
            "risk": rec.get("risk") or card.get("risk"),
            "review_required": bool(rec.get("review_required")),
            "axes": rec.get("task_axes") or {},
            "card_content_hash": rec.get("card_content_hash"),
        }
        tier = rec.get("tier") or kp.choose_tier(
            str(row["task_class"] or "general"), int(row["priority"] or 0))
        try:
            state = kp._state(row, tier, cands, band_info)
            questions = kp._model_questions(cands)
        except Exception:
            continue
        rows.append({
            "board": rec.get("board"),
            "task_id": rec.get("task_id"),
            "content_hash": rec.get("card_content_hash"),
            "task_class": rec.get("task_class"),
            "priority": rec.get("priority"),
            "tier": tier,
            "band": rec.get("band"),
            "requested_band": rec.get("requested_band"),
            "band_info": band_info,
            "state": state,
            "questions": questions,
            "candidates": cands,
            "historical_chosen": rec.get("chosen_model"),
            "historical_source": rec.get("decision_source"),
            "task_status": card.get("status"),
            "fallback_reason": rec.get("fallback_reason"),
        })
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(json.dumps(r, default=str)
                             for r in rows) + ("\n" if rows else ""))
    summary = {"rows": len(rows), "out": str(out),
               "generated_at": time.time()}
    print(json.dumps(summary, indent=2) if args.json else summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
