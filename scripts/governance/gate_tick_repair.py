#!/usr/bin/env python3
"""Gate-tick misclassification repair — D-165 follow-up (card t_711c3c70; decision coined D-136 on pr/d136-recon-tier).

Reports (and with --apply, repairs) cards that are sitting in status='blocked'
purely because gate_tick.py classified them into the *code* tier before D-165.
Only cards that carry a `gate-tick: BLOCKED` comment AND whose last kanban
block-event is not newer than that comment (i.e. the block came from the raw
`update tasks set status='blocked'` that gate_tick.py performs, not from a real
kanban_block) are in scope. Each repaired card is re-evaluated live; a card that
still evaluates to `block` under the current spec is left untouched.

Read-only unless --apply.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

GOV = Path.home() / ".hermes" / "bot" / "governance"
sys.path.insert(0, str(GOV))
import gate_engine as ge  # type: ignore

BOARDS = Path.home() / ".hermes" / "kanban" / "boards"

NOTE = ("gate-tick: D-165 repair — restored to done. This card was blocked by the "
        "pre-D-165 tier misclassification: the board had no entry in "
        "`board_tiers`, so `classify_tier()` fell back to `default_tier: code`, and "
        "the code tier demands `ci_evidence` / `pushed_or_consolidated` / "
        "`cold_cross_family_review`, which a read-only recon card with no repo, no "
        "commit, no PR and no CI workflow can never satisfy. `board_tiers."
        "house-keeping = recon` (advisory; requires only review_artifact + "
        "secrets_clean) now applies. See card t_711c3c70.")


def scan(apply: bool) -> dict:
    gates = ge.load_gates()
    out, restored = [], []
    for db in sorted(BOARDS.glob("*/kanban.db")):
        board = db.parent.name
        conn = sqlite3.connect(str(db))
        try:
            try:
                tasks = conn.execute(
                    "select id, title from tasks where status='blocked'").fetchall()
            except sqlite3.OperationalError:
                continue
            for tid, title in tasks:
                gc = conn.execute(
                    "select max(created_at) from task_comments where task_id=? and "
                    "author='gate-tick' and body like 'gate-tick: BLOCKED%'",
                    (tid,)).fetchone()[0]
                if not gc:
                    continue
                be = conn.execute(
                    "select max(created_at) from task_events where task_id=? and "
                    "kind='blocked'", (tid,)).fetchone()[0]
                if be and be > gc:
                    # blocked again later for a real reason -> leave alone
                    out.append({"board": board, "id": tid, "scope": False,
                                "why": "later real block event", "title": title})
                    continue
                res = ge.evaluate_task(board, tid, gates)
                verdict = res.get("verdict")
                rec = {"board": board, "id": tid, "verdict": verdict,
                       "tier": res.get("tier"), "missing": res.get("missing"),
                       "enforce": res.get("enforce"), "title": title}
                if verdict in ("pass", "warn"):
                    out.append(dict(rec, scope=True))
                    if apply:
                        conn.execute("update tasks set status='done', "
                                     "completed_at=coalesce(completed_at,?) "
                                     "where id=?", (int(time.time()), tid))
                        conn.execute(
                            "insert into task_comments (task_id, author, body, "
                            "created_at) values (?,?,?,?)",
                            (tid, "gate-tick", NOTE, int(time.time())))
                else:
                    out.append(dict(rec, scope=False, why="still blocked by spec"))
            if apply:
                conn.commit()
        finally:
            conn.close()
    restored = [f"{r['board']}/{r['id']}" for r in out if r.get("scope")]
    return {"applied": apply, "scanned": len(out), "restored": restored, "rows": out}


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    res = scan(a.apply)
    if a.json:
        print(json.dumps(res, indent=1))
    else:
        for r in res["rows"]:
            flag = "RESTORE" if r.get("scope") else "skip"
            print(f"[{flag}] {r['board']}/{r['id']} tier={r.get('tier')} "
                  f"verdict={r.get('verdict')} missing={r.get('missing')} "
                  f"{r.get('why','')} | {r['title'][:55]}")
        print(f"{'APPLIED' if a.apply else 'DRY-RUN'}: "
              f"{len(res['restored'])} card(s) restorable")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
