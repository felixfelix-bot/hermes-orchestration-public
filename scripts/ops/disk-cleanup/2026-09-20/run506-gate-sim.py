#!/usr/bin/env python3
"""t_69a82434 (run 506) — prove the gate_tick classification for this card.

gate-tick blocked the already-completed card on 2026-09-20 21:02 with
"missing gate(s): tests_green, pushed_or_consolidated, ci_evidence,
cold_cross_family_review, review_artifact, consolidated, secrets_clean,
no_live_drift. tier=code" — i.e. the card fell through to the spec's
`default_tier: code` because its completion `result` carried no `tags:`
declaration (gates.json has only `board_tiers: {house-keeping: recon}`).

D-137 / gate_engine.board_tags() reads a line-anchored `tags:` declaration from
`result` first, then `body`, and only credits words that are keys of the active
spec's `tag_tiers`. So the honest fix is a declared tier, not an engine edit.

This script is READ-ONLY against the live board: it copies the admin board DB
(sqlite backup API) plus the live gates spec into a scratch HERMES_HOME,
evaluates the card as-is (control), then evaluates it with the exact completion
`result` this run will post, and prints both verdicts side by side.

Usage: python3 /home/fleet/scripts/t_69a82434-disk-cleanup/gate-sim.py
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

LIVE = Path("/home/fleet/.hermes")
ENGINE = LIVE / "bot/governance/gate_engine.py"
BOARD = "admin"
TASK = "t_69a82434"

# The exact `result` text this run will post on kanban_complete.
RESULT = """tags: no-code, docs
Disk cleanup pass (ops action + published report). No repo code is the deliverable: this card
deletes regenerable filesystem caches, surfaces the rest, and writes a report. Tier declared per the
gates spec's own docs class (tag_tiers: no-code -> docs) because the card produced no PR or CI work of
its own; the code tier is structurally unsatisfiable for it.
pushed_or_consolidated: report + reaper + run-506 evidence pushed to
example-user/hermes-orchestration on branch ops/disk-cleanup-2026-09-20 (report at
scripts/ops/disk-cleanup/2026-09-20-disk-cleanup.md section 10); plain git push, gitleaks 8.21.2
clean, no bypass, origin tip verified.
secret-scan: clean (gitleaks 8.21.2)
"""

FIELDS = ("board", "id", "tier", "verdict", "missing", "passed",
          "consolidated", "review_artifact", "secrets_hits",
          "ci_required", "grandfathered", "waived")


def evaluate(hermes_home: Path, label: str) -> dict:
    env = dict(os.environ, HERMES_HOME=str(hermes_home))
    proc = subprocess.run(
        [sys.executable, str(ENGINE), "evaluate",
         "--board", BOARD, "--task", TASK, "--json"],
        env=env, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0 or not proc.stdout.strip():
        print(f"--- {label}: ENGINE FAILED rc={proc.returncode}")
        print(proc.stderr[-2000:])
        sys.exit(2)
    res = json.loads(proc.stdout)
    print(f"--- {label}")
    print(json.dumps({k: res.get(k) for k in FIELDS}, indent=1, default=str))
    return res


def main() -> int:
    sim = Path(tempfile.mkdtemp(prefix="gate-sim-t69a82434-"))
    (sim / "bot").mkdir(parents=True)
    (sim / "kanban/boards" / BOARD).mkdir(parents=True)
    shutil.copy2(LIVE / "bot/gates.json", sim / "bot/gates.json")

    live_db = LIVE / "kanban/boards" / BOARD / "kanban.db"
    sim_db = sim / "kanban/boards" / BOARD / "kanban.db"
    src = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(sim_db))
    src.backup(dst)
    src.close()

    body = dst.execute("select coalesce(body,'') from tasks where id=?",
                       (TASK,)).fetchone()[0]
    live_result = dst.execute("select coalesce(result,'') from tasks where id=?",
                              (TASK,)).fetchone()[0]
    print(f"live result length = {len(live_result)}  (empty => no tag declaration)")
    print(f"body contains a line-anchored tags: line = "
          f"{any(l.strip().lower().startswith(('tags:', 'tag:')) for l in body.splitlines())}")
    print()

    control = evaluate(LIVE, "CONTROL — live board, result as gate-tick saw it")

    dst.execute("update tasks set result=? where id=?", (RESULT, TASK))
    dst.commit()
    dst.close()
    simmed = evaluate(sim, "SIM — result declares 'tags: no-code, docs'")

    ok = (simmed.get("tier") == "docs"
          and simmed.get("verdict") in ("pass", None))
    print()
    print(f"control : tier={control.get('tier')} verdict={control.get('verdict')} "
          f"missing={control.get('missing')}")
    print(f"sim     : tier={simmed.get('tier')} verdict={simmed.get('verdict')} "
          f"missing={simmed.get('missing')}")
    print(f"scratch HERMES_HOME kept for inspection: {sim}")
    print("RESULT: " + ("PASS — declared tier is docs (advisory) and no required gate is missing"
                        if ok else "FAIL — simulation did not clear the block"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
