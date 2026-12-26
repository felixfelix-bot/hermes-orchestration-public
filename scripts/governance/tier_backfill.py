#!/usr/bin/env python3
"""tier_backfill.py — tier-drift report + operator-driven board_tiers backfill.

Root cause of a large slice of the frozen `blocked` bin: a card's gate tier is
resolved from ``tasks.result`` then ``tasks.body`` and **never** from comments
(`gate_engine.classify_tier`). A completion card whose ``result`` is empty falls
through to ``default_tier: code`` and is demanded ``ci_evidence`` /
``review_artifact`` / ``review_published`` that read-only recon work can never
produce — then gate_tick blocks it forever. See
`state/manager/skills/devops/kanban-cli-operations/references/fleet-gate-unblock-drift.md`.

This tool is the SAFE half of the fix:

  * default: READ-ONLY report of blocked `code`-tier cards with an empty
    ``result`` (the misclassification candidates), grouped by board;
  * ``--apply board=tier``: write ``board_tiers[board]=tier`` into the live
    ``gates.json`` for boards the OPERATOR names. A board-level tier is a
    deliberate policy decision, so it is never inferred autonomously; the report
    only recommends. Idempotent; a ``.bak`` is written on first change.

Usage:
  tier_backfill.py [--board B ...] [--json]
  tier_backfill.py --apply house-keeping=recon balloon=docs
"""
from __future__ import annotations

import argparse
import json
import os
import time
import shutil
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore



STATE = Path(os.environ.get(
    "TIER_BACKFILL_STATE",
    str(Path.home() / ".hermes" / "bot" / "tier_backfill_state.json")))


def _load_state() -> dict:
    try:
        d = json.loads(STATE.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(d: dict) -> None:
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(d, indent=1, sort_keys=True))
    except OSError:
        pass  # state is a courtesy; never fail the report on it


def _filter_new(rows: list, state: dict) -> tuple[list, dict]:
    """Split rows into (new, seen). Updates `state` in place with announce counts."""
    new_rows, seen_rows = [], []
    now = time.time()
    for r in rows:
        key = f"{r['board']}/{r['id']}"
        ent = state.get(key)
        if ent is None:
            state[key] = {"first": now, "announces": 1, "title": r["title"][:80]}
            new_rows.append(r)
        else:
            ent["announces"] = int(ent.get("announces", 1)) + 1
            ent["last"] = now
            seen_rows.append(r)
    return new_rows, seen_rows


def _boards(slugs):
    if slugs:
        return [ge.BOARDS / s for s in slugs]
    return sorted(p.parent for p in ge.BOARDS.glob("*/kanban.db"))


def _cols(conn):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def scan(slugs, gates):
    """Blocked, default-code-tier cards with an empty result (candidates)."""
    out = []
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            cols = _cols(conn)
            if "result" not in cols:
                continue
            rows = conn.execute(
                "select id, coalesce(title,''), coalesce(result,'') from tasks "
                "where status='blocked'").fetchall()
        except sqlite3.Error:
            conn.close()
            continue
        for tid, title, result in rows:
            if (result or "").strip():
                continue
            # task_id MUST flow through: card_tiers overrides are keyed
            # "board:task_id" and a bare classify_tier(board) call silently bypasses
            # them, making the backfill report diverge from live gating (cold review
            # of this PR, blocking).
            tier = ge.classify_tier(bdir.name, [], gates, task_id=tid)
            if tier != "code":
                continue
            out.append({"board": bdir.name, "id": tid, "title": title[:100],
                        "tier": tier, "suggested": "recon|docs",
                        "why": "blocked code-tier card with empty result"})
        conn.close()
    return out


def apply_board_tiers(pairs, gates_path=None):
    """Write board_tiers[board]=tier for each `board=tier` pair. Idempotent."""
    path = Path(gates_path or ge.GATES)
    spec = json.loads(path.read_text())
    bt = spec.setdefault("board_tiers", {})
    changed = {}
    for pair in pairs:
        board, _, tier = pair.partition("=")
        board, tier = board.strip(), tier.strip()
        if not board or not tier:
            continue
        if bt.get(board) != tier:
            changed[board] = tier
            bt[board] = tier
    if changed:
        if not path.with_suffix(path.suffix + ".bak").exists():
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        path.write_text(json.dumps(spec, indent=1))
    return changed


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--apply", nargs="*", default=None, metavar="board=tier")
    ap.add_argument("--gates")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--all", action="store_true",
                    help="list every candidate, including already-announced ones")
    ap.add_argument("--forget", action="store_true",
                    help="clear the announced-state (everything reports as new again)")
    args = ap.parse_args(argv)

    if args.apply is not None:
        changed = apply_board_tiers(args.apply, gates_path=args.gates)
        print(json.dumps({"changed": changed}, indent=1) if args.json
              else f"[tier-backfill] board_tiers updated: {changed}")
        return 0

    gates = ge.load_gates()
    rows = scan(args.boards, gates)
    by_board: dict[str, int] = {}
    for r in rows:
        by_board[r["board"]] = by_board.get(r["board"], 0) + 1
    if args.json:
        print(json.dumps({"count": len(rows), "by_board": by_board, "rows": rows},
                         indent=1))
    else:
        state = _load_state()
        if args.forget:
            state = {}
            _save_state(state)
            print("[tier-backfill] announced-state cleared")
            return 0
        new_rows, seen_rows = _filter_new(rows, state)
        _save_state(state)
        shown = rows if args.all else new_rows
        for r in shown:
            print(f"[candidate] {r['board']}/{r['id']} tier={r['tier']} "
                  f"| {r['title']}")
        if seen_rows and not args.all:
            print(f"[tier-backfill] {len(new_rows)} NEW of {len(rows)} candidate(s); "
                  f"{len(seen_rows)} already announced before (use --all to re-list)")
        else:
            print(f"[tier-backfill] {len(rows)} misclassification candidate(s); "
                  f"by board: {by_board}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
