#!/usr/bin/env python3
"""gate_tick's completion-pending block MUST be a STICKY block (D-144 loop, 2026-10-06).

Why this test exists (production incident, board `contextvm-services`):

`gate_tick` blocks a `done` card whose gates are unsatisfied by writing
`status='blocked'` DIRECTLY (no event). Core's `_has_sticky_block`
(`hermes_cli/kanban_db.py`) decides stickiness from the most recent
`blocked`/`unblocked` row in `task_events` — with no `blocked` event the card
looks like a *dependency* block, so `recompute_ready` immediately auto-promotes
it back to `ready` (the phantom `promoted` event). The dispatcher then re-runs a
deliverable that was already finished and merged.

Observed on 2026-10-06: t_abd9e766 (E1) and t_35fd8871 (T1, PR already merged)
were both flipped done -> ready with NO preceding `unblocked` event; loads of a
full worker session were spent re-doing landed work while gate_tick's own
cycle-breaker (blocks >= 2) was the only thing that eventually stopped it.

The invariant asserted here is exactly the one core relies on:
    after gate_tick blocks a card, the most recent `blocked`/`unblocked`
    event for that card must be `blocked`.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


SCHEMA = """
create table tasks (id text primary key, title text, body text, assignee text,
                    result text, status text, completed_at integer, created_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
create table task_events (id integer primary key autoincrement, task_id text,
                          run_id integer, kind text, payload text, created_at integer);
"""

SPEC = {"version": 1, "default_tier": "code",
        "tiers": {"code": {"enforce": "block", "coverage_threshold": 80,
                           "require": ["tests_green", "ci_evidence",
                                       "cold_cross_family_review",
                                       "pushed_or_consolidated"],
                           "review": {"required": True, "cross_family": True},
                           "ci_evidence": {"timeout": 20}},
                  "docs": {"enforce": "advisory", "require": ["pushed_or_consolidated"]}},
        "tag_tiers": {"docs": "docs"},
        "families": {"glm": "zhipu", "kimi": "moonshot", "deepseek": "deepseek"}}


def make_tool(tmp: Path, rc: int) -> str:
    marker = tmp / "tool_calls.log"
    p = tmp / "ngit_ci_evidence.py"
    p.write_text("#!/usr/bin/env python3\n"
                 "import sys\n"
                 f"open({str(marker)!r}, 'a').write('call\\n')\n"
                 "sys.stdout.write('[]')\n"
                 f"sys.exit({rc})\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def sticky(conn, tid):
    """Mirror of hermes_cli/kanban_db.py:_has_sticky_block (latest blocked/unblocked)."""
    row = conn.execute(
        "select kind from task_events where task_id=? and kind in ('blocked','unblocked') "
        "order by id desc limit 1", (tid,)).fetchone()
    return bool(row) and row[0] == "blocked"


def main():
    with tempfile.TemporaryDirectory() as d:
        home = Path(d)
        (home / "bot").mkdir(parents=True)
        (home / "bot" / "gates.json").write_text(json.dumps(SPEC))
        prof = home / "profiles" / "worker-base"
        prof.mkdir(parents=True)
        (prof / "config.yaml").write_text("model:\n  default: glm-5.2\n")
        board = home / "kanban" / "boards" / "b1"
        board.mkdir(parents=True)
        db = board / "kanban.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(SCHEMA)
        now = int(time.time())
        # A finished deliverable whose gates cannot be satisfied (the production
        # shape: code tier, no ci_evidence, no review) — e.g. a repo with no
        # ngit-CI watch entry. This is what loops.
        conn.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                     ("t_loop", "done but ungated", "no evidence at all",
                      "worker-base", "no evidence at all", "done", now, now - 100000))
        conn.commit()
        conn.close()

        os.environ["HERMES_HOME"] = str(home)
        os.environ["NGIT_CI_EVIDENCE_BIN"] = make_tool(home, 0)
        os.environ["GATES_ENFORCE_SINCE_TS"] = str(now - 1000)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
        import gate_engine as ge  # noqa: E402
        import gate_tick as gt  # noqa: E402

        gates = ge.load_gates()
        changes = gt.tick([], 1440, gates)
        by_id = {c.get("id"): c for c in changes}
        check("card_was_evaluated_as_block",
              by_id.get("t_loop", {}).get("verdict") == "block")

        conn = sqlite3.connect(str(db))
        status = conn.execute("select status from tasks where id='t_loop'").fetchone()[0]
        check("status_is_blocked", status == "blocked")

        # THE REGRESSION: without a `blocked` event the block is not sticky and
        # recompute_ready promotes the card straight back to ready.
        check("block_is_sticky_after_tick", sticky(conn, "t_loop") is True)

        # And the tick must not have jumped the card to ready itself.
        check("status_not_silently_promoted", status != "ready")
        conn.close()

        # A board whose DB has no task_events table must not crash the tick.
        legacy = home / "kanban" / "boards" / "b_legacy"
        legacy.mkdir(parents=True)
        lc = sqlite3.connect(str(legacy / "kanban.db"))
        lc.executescript("""
create table tasks (id text primary key, title text, body text, assignee text,
                    result text, status text, completed_at integer, created_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
""")
        lc.execute("insert into tasks values (?,?,?,?,?,?,?,?)",
                   ("t_legacy", "legacy", "no evidence", "worker-base",
                    "no evidence", "done", now, now - 100000))
        lc.commit()
        lc.close()
        gt.tick([], 1440, gates)  # must not raise
        check("legacy_board_without_task_events_survives", True)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
