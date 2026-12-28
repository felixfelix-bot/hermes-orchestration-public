"""Re-evaluate the 134 re-tiered cards under the LIVE gates; unblock the ones now passing.

The card_tiers batches changed classification, but the cards are still status='blocked'
from old gate_tick runs. gate_tick itself only re-evaluates on its own cadence and its
repair tool targets a different population (pre-D-165 board_tiers). This pass:

  1. for each card_tiers override entry, run evaluate_task live
  2. if the card now evaluates PASS under its docs tier -> status 'ready'
     (work-visible again; a worker can pick it up and close it properly)
  3. if it still evaluates block -> leave blocked, record why
Read-only unless --apply. Manifest written either way.
"""
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, "/home/fleet/worktrees/_ho-clone/scripts/governance")
import gate_engine as ge  # noqa: E402

BOARDS = Path.home() / ".hermes" / "kanban" / "boards"
GATES = ge.load_gates()
APPLY = "--apply" in sys.argv

overrides = (GATES.get("card_tiers") or {})
out = {"applied": APPLY, "unblocked": [], "still_blocked": [], "missing": []}

for key, tier in sorted(overrides.items()):
    board, tid = key.split(":", 1)
    db = BOARDS / board / "kanban.db"
    if not db.exists():
        out["missing"].append(key)
        continue
    con = sqlite3.connect(db)
    row = con.execute("select status from tasks where id=?", (tid,)).fetchone()
    if not row:
        out["missing"].append(key)
        con.close()
        continue
    if row[0] != "blocked":
        con.close()
        continue                     # already moved on
    res = ge.evaluate_task(board, tid, gates=GATES)
    if res.get("verdict") in ("pass", "warn", "waived", "grandfathered"):
        if APPLY:
            con.execute("update tasks set status='ready' where id=?", (tid,))
            con.execute(
                "insert into task_comments (task_id, author, body, created_at) "
                "values (?,?,?,?)",
                (tid, "manager",
                 "gate-tick: card_tiers re-tier (%s->%s) — evaluate_task now passes; "
                 "restored to ready. Card was blocked demanding code-tier gates a "
                 "read-only card cannot satisfy (2026-10-21 triage)." % (res.get("tier"), tier),
                 str(int(time.time()))))
            con.commit()
        out["unblocked"].append(key)
    else:
        out["still_blocked"].append({"key": key, "missing": res.get("missing")})
    con.close()

p = Path.home() / ".hermes/bot/card_tiers_unblock_2026-10-21.json"
p.write_text(json.dumps(out, indent=1))
print(f"APPLY={APPLY}")
print(f"  unblocked -> ready: {len(out['unblocked'])}")
print(f"  still blocked:      {len(out['still_blocked'])} (docs tier has its own gates; see manifest)")
print(f"  missing/archived:   {len(out['missing'])}")
if not APPLY:
    print("\n(dry-run: re-run with --apply to move them)")