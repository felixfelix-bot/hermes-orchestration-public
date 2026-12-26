#!/usr/bin/env python3
"""spatial_assignment_alert.py — catch a spatial card assigned to a non-spatial lane.

The completion gate (`capability_routing` enforce) only fires when a card is
evaluated. A misassigned spatial card can therefore RUN TO COMPLETION on a
text-only DeepSeek lane (wasted work) before it is rejected. This scheduled scan
looks at every active, assigned card on a scoped board and asks the same
capability verdict the completion gate uses — but EARLY, while the card can
still be reassigned.

Read-only by default (posts one operator alert). `--park` blocks each offender
with `kind=capability` so a human fixes the assignment instead of burning the
wrong lane.

Exit 0 clean (or alert suppressed), 1 mismatch found, 2 usage error.

Usage:
  spatial_assignment_alert.py [--boards balloon proteomics] [--park]
                              [--no-alert] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
BOARDS_DIR = HOME / ".hermes" / "kanban" / "boards"


def _load_modules():
    """Import gate_engine + spatial_capability from the first dir that has them."""
    here = Path(__file__).resolve().parent
    for c in (here, here / ".." / ".." / "governance",
              HOME / ".hermes" / "scripts"):
        c = c.resolve()
        if (c / "gate_engine.py").is_file() and (c / "spatial_capability.py").is_file():
            sys.path.insert(0, str(c))
            break
    import gate_engine as ge  # noqa: E402
    import spatial_capability as sc  # noqa: E402
    return ge, sc


def scoped_boards(sc) -> list[str]:
    try:
        policy = sc.load_policy()
    except Exception:
        policy = {}
    try:
        return sorted(sc.scoped_boards(policy))
    except Exception:
        return []


ACTIVE_SQL = ("select id, assignee, status, title from tasks "
              "where status not in ('done','archived') "
              "and assignee is not null and trim(assignee) <> ''")


def load_cards(board: str, boards_dir: Path = BOARDS_DIR) -> list[tuple]:
    db = Path(boards_dir) / board / "kanban.db"
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return conn.execute(ACTIVE_SQL).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def scan(cards_by_board: dict, evaluate) -> list[dict]:
    """Pure: return every applicable card whose assigned lane is incapable."""
    out = []
    for board, cards in cards_by_board.items():
        for tid, assignee, status, title in cards:
            try:
                r = evaluate(board, tid)
            except Exception as e:  # never let one card abort the scan
                out.append({"board": board, "id": tid, "assignee": assignee,
                            "status": status, "title": title,
                            "kind": "error",
                            "reason": f"evaluation error: {e}"})
                continue
            if r.get("spatial_capability_applicable") and not r.get("spatial_capability_ok"):
                out.append({
                    "board": board, "id": tid, "assignee": assignee,
                    "status": status, "title": title,
                    "kind": "mismatch",
                    "reason": r.get("spatial_capability_reason", ""),
                })
    return out


def park(board: str, tid: str, reason: str, *, hermes_bin: str | None = None,
         run=subprocess.run) -> int:
    binp = hermes_bin or os.path.join(os.path.expanduser("~"), ".local", "bin", "hermes")
    note = f"spatial_card_on_non_spatial_lane: {reason}"[:300]
    try:
        p = run([binp, "kanban", "--board", board, "block", "--kind", "capability",
                 tid, note], capture_output=True, text=True)
        return p.returncode
    except Exception:
        return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--boards", nargs="*", default=None)
    ap.add_argument("--boards-dir", default=str(BOARDS_DIR))
    ap.add_argument("--park", action="store_true")
    ap.add_argument("--no-alert", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    ge, sc = _load_modules()
    boards = a.boards or scoped_boards(sc)
    if not boards:
        ap.error("no scoped boards (capability_routing.yaml missing?)")
    cards = {b: load_cards(b, Path(a.boards_dir)) for b in boards}
    mismatches = scan(cards, lambda b, t: ge.evaluate_task(b, t))

    if a.json:
        print(json.dumps({"boards": boards, "mismatches": mismatches}, indent=1))
    else:
        for m in mismatches:
            print(f"[{m.get('kind', 'mismatch')}] {m['board']}/{m['id']} "
                  f"assignee={m['assignee']} status={m['status']} :: {m['reason']}")
        if not mismatches:
            print("spatial assignment: clean (no spatial card on a non-spatial lane)")

    if mismatches:
        parked_n = 0
        if a.park:
            # NEVER park on an evaluation error: a transient read failure must
            # not block a legitimate card (cold review).
            for m in mismatches:
                if m.get("kind") != "mismatch":
                    continue
                rc = park(m["board"], m["id"], m["reason"])
                if rc == 0:
                    parked_n += 1
                else:
                    print(f"park failed for {m['board']}/{m['id']} rc={rc}",
                          file=sys.stderr)
        if not a.no_alert:
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                import operator_alert as oa
            except Exception as e:
                oa = None
                print(f"spatial-assignment-alert: operator_alert unavailable: {e}",
                      file=sys.stderr)
            if oa is not None:
                detail = ", ".join(
                    ("[error] " if m.get("kind") == "error" else "")
                    + f"{m['board']}/{m['id']}->{m['assignee']}"
                    for m in mismatches[:8])
                try:
                    print(oa.post_alert(
                        f"spatial card on a non-spatial lane: {detail}"
                        + (f" (parked {parked_n})" if parked_n else ""),
                        topic="spatial-assignment-mismatch", cooldown_s=21600.0))
                except Exception as e:
                    print(f"spatial-assignment-alert: post_alert failed: {e}",
                          file=sys.stderr)
    return 0 if not mismatches else 1


if __name__ == "__main__":
    raise SystemExit(main())
