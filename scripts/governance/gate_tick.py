#!/usr/bin/env python3
"""gate_tick.py — scheduled tiered gate enforcement (D-128).

Scans tasks that are `done` and evaluates their completion evidence with
gate_engine. code-tier tasks missing a required gate are blocked (hard) with an
explanatory comment; docs-tier tasks are flagged (advisory) only. Idempotent per
task via a state file. Empty stdout except when something changed (Hermes cron
--no-agent friendly).

Usage:
  gate_tick.py [--board B ...] [--since-min N] [--report] [--json]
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
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

HERMES = ge.HERMES
BOARDS = ge.BOARDS
STATE = HERMES / "bot" / "gate_tick_state.json"


def _boards(slugs):
    if slugs:
        return [BOARDS / s for s in slugs]
    return sorted(p.parent for p in BOARDS.glob("*/kanban.db"))


def _load():
    try:
        return json.loads(STATE.read_text())
    except Exception:
        return {}


def _save(s):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1))


def _cols(conn):
    """Task-table columns (block_kind is not present on every board/migration)."""
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def _comment(conn, tid, body):
    conn.execute(
        "insert into task_comments (task_id, author, body, created_at) "
        "values (?,?,?,?)", (tid, "gate-tick", body, int(time.time())))


def _block_event(conn, tid, res):
    """Append the `blocked` event that makes a completion block STICKY.

    Core's `_has_sticky_block` (hermes_cli/kanban_db.py) decides stickiness from
    the most recent `blocked`/`unblocked` row in `task_events` (see #28712).
    Writing only `status='blocked'` writes NO event, so the block looks like a
    *dependency* block and `recompute_ready` auto-promotes the card straight
    back to `ready` — the dispatcher then re-runs a deliverable that is already
    finished. That is the D-144 loop; observed 2026-10-06 on
    `contextvm-services` t_abd9e766 and t_35fd8871 (PR #10 already merged),
    where both cards flipped `done` -> `ready` with no preceding `unblocked`
    event and each pass burned a full worker session.

    With this event the card stays blocked until somebody explicitly
    `hermes kanban unblock`s it — which is the intent for completion-pending:
    the work is done, only the gate evidence is missing, and a re-run cannot
    manufacture a structurally unreachable gate (e.g. `ci_evidence` on a repo
    with no ngit-CI watch entry).

    Boards without `task_events` (pre-migration) keep the old eventless
    behaviour rather than crashing the tick.
    """
    try:
        conn.execute(
            "insert into task_events (task_id, run_id, kind, payload, created_at) "
            "values (?,?,?,?,?)",
            (tid, None, "blocked",
             json.dumps({"source": "gate-tick",
                         "block_kind": "completion",
                         "missing": list(res.get("missing") or []),
                         "tier": res.get("tier"),
                         "note": "completion-pending; sticky so recompute_ready "
                                 "cannot re-dispatch a finished card"}),
             int(time.time())))
    except sqlite3.OperationalError:
        pass  # legacy board: no task_events table — keep the eventless block


def _waive(gates, board, tid, res):
    """Record an operator-visible waiver so a looping card stops being re-blocked.

    Written into the live gates.json `task_waivers`, because that is the one map
    `evaluate_task` already honours for exactly this shape of card: completion is
    real, but some gate is structurally unsatisfiable. `operator` is set to
    "gate-tick-breaker" on purpose — this stops the churn, it does NOT bless the
    card. A human must confirm the deliverable and keep or delete the waiver.
    """
    import datetime as _dt
    try:
        spec = json.loads(ge.GATES.read_text())
    except Exception:
        return False
    entry = {
        "reason": (f"CYCLE BREAKER (D-144): gate_tick blocked this card for "
                   f"completion twice and it re-completed twice — a dispatch loop, "
                   f"not progress. Last missing gate(s): "
                   f"{', '.join(res.get('missing') or [])} (tier={res.get('tier')}). "
                   f"The work appears complete and the gate is structurally "
                   f"unsatisfiable for this card. OPERATOR: confirm the deliverable, "
                   f"then keep or delete this waiver."),
        "operator": "gate-tick-breaker",
        "at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
    }
    w = spec.setdefault("task_waivers", {})
    w[f"{board}:{tid}"] = entry
    ge.GATES.write_text(json.dumps(spec, indent=1))
    gates.setdefault("task_waivers", {})[f"{board}:{tid}"] = entry
    return True


def tick(slugs, since_min, gates, report=False):
    cutoff = int(time.time()) - since_min * 60
    state = _load()
    dirty = False
    changes = []
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        board = bdir.name
        conn = sqlite3.connect(str(db))
        try:
            try:
                rows = conn.execute(
                    "select id from tasks where status='done' and "
                    "(completed_at is null or completed_at>=?)", (cutoff,)).fetchall()
            except sqlite3.OperationalError:
                continue  # not a kanban board db (or pre-migration) — skip
            for (tid,) in rows:
                key = f"{board}:{tid}"
                prev = state.get(key) if isinstance(state.get(key), dict) else {
                    "verdict": state.get(key), "head": None}
                row = conn.execute(
                    "select coalesce(result,'') from tasks where id=?", (tid,)).fetchone()
                text = ge.evidence_text(conn, tid, row[0] if row else "")
                ev = ge.parse_ci_evidence(text)
                cur_head = ev.get("head") if ev else None
                # Skip only stable passes (re-check blocked tasks every tick).
                if prev.get("verdict") == "pass" and prev.get("head") == cur_head:
                    continue
                res = ge.evaluate_task(board, tid, gates)
                verdict = res.get("verdict")
                if verdict in (None, "pass", "grandfathered", "waived"):
                    state[key] = {"verdict": verdict, "head": cur_head}
                    dirty = True
                    continue
                # Skip only STABLE verdicts that need no action: a pass, a
                # grandfather, or a card we already waived. A `done` card that we
                # previously blocked for completion is NOT stable — it is `done`
                # again precisely because something re-ran it since. Skipping it
                # was the second half of the D-144 loop: the tick left the card
                # `done`, the dispatcher picked it up, a worker ran it, it
                # completed, and the tick skipped it again next pass. Blocks must
                # always be re-evaluated so the counter climbs and the breaker fires.
                if (prev.get("verdict") == verdict and prev.get("head") == cur_head
                        and verdict in (None, "pass", "grandfathered", "waived")):
                    continue
                missing = ", ".join(res.get("missing", []))
                ci = res.get("ci") or {}
                ci_note = (f" ci_evidence={ci.get('verdict')} "
                           f"exit={ci.get('exit')}" if ci else "")
                blocks = int(prev.get("completion_blocks") or 0)
                # Persistent-block tracking (blocked-bin resolution): remember
                # the FIRST tick that blocked this card for completion, so the
                # `blocked-bin` digest can age it and escalate a structurally
                # unsatisfiable gate to the operator instead of freezing it
                # forever. Preserved across ticks while the card stays blocked.
                first_block_at = prev.get("first_completion_block_at")
                if verdict == "block" and not first_block_at:
                    first_block_at = int(time.time())

                # CYCLE BREAKER (D-144). Two completion-blocks followed by two
                # re-completions is a loop, not progress: the offload layer re-runs
                # the card, the worker finishes it `done` again, and gate_tick
                # blocks it again — every tick, forever. Observed cost: a full
                # worker session per 10 minutes on an already-merged deliverable.
                # `consecutive_failures` never trips because each run *succeeds*.
                # So stop churning here and hand the card to the operator.
                if verdict == "block" and not report and blocks >= 2:
                    _waive(gates, board, tid, res)
                    _comment(conn, tid,
                             f"gate-tick: CYCLE BREAKER TRIPPED — blocked for "
                             f"completion {blocks}x and re-completed each time. "
                             f"Missing gate(s): {missing}.{ci_note} "
                             f"tier={res.get('tier')}. A waiver was written so this "
                             f"card stops being re-dispatched in a loop. An operator "
                             f"must confirm the deliverable, then keep or delete the "
                             f"waiver in gates.json (task_waivers).")
                    conn.commit()
                    state[key] = {"verdict": "waived", "head": cur_head,
                                  "completion_blocks": blocks,
                                  "first_completion_block_at": first_block_at}
                    dirty = True
                    changes.append(res)
                    continue

                if verdict == "block" and not report:
                    # Completion-pending is NOT an operator block: the work is
                    # done, only the gate evidence is missing (e.g. cross-family
                    # review during a provider outage). Tag it distinctly so the
                    # blocked-triage/offload layers don't treat it as
                    # operator-gated and re-run the card. Skip if already tagged
                    # (idempotent — never re-comment/re-block the same card).
                    has_bk = "block_kind" in _cols(conn)
                    if has_bk:
                        cur = conn.execute(
                            "select status, coalesce(block_kind,'') from tasks where id=?",
                            (tid,)).fetchone()
                        if cur and cur[0] == "blocked" and cur[1] == "completion":
                            state[key] = {"verdict": verdict, "head": cur_head,
                                          "first_completion_block_at": first_block_at}
                            dirty = True
                            continue
                    _comment(conn, tid,
                             f"gate-tick: BLOCKED (completion-pending) — missing gate(s): "
                             f"{missing}.{ci_note} tier={res.get('tier')} "
                             f"author_family={res.get('author_family')}. "
                             "Resolve the evidence and re-run to pass.")
                    if has_bk:
                        conn.execute("update tasks set status='blocked', "
                                     "block_kind='completion' where id=?", (tid,))
                    else:
                        conn.execute("update tasks set status='blocked' where id=?", (tid,))
                    # Make the block STICKY (see _block_event): without the
                    # event, recompute_ready treats it as a dependency block and
                    # auto-promotes the finished card back to `ready`.
                    _block_event(conn, tid, res)
                else:
                    _comment(conn, tid,
                             f"gate-tick: advisory — missing gate(s): {missing}"
                             f"{ci_note} (tier={res.get('tier')}).")
                conn.commit()
                state[key] = {"verdict": verdict, "head": cur_head,
                              "completion_blocks": blocks + 1
                              if verdict == "block" else blocks,
                              "first_completion_block_at": first_block_at}
                dirty = True
                changes.append(res)
        finally:
            conn.close()
    if dirty and not report:
        _save(state)
    return changes


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--since-min", type=int, default=1440)
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    gates = ge.load_gates()
    changes = tick(args.boards, args.since_min, gates, report=args.report)
    if args.json:
        print(json.dumps(changes, indent=1))
    elif changes:
        for c in changes:
            print(f"[gate-tick] {c.get('board')}/{c.get('id')} "
                  f"tier={c.get('tier')} verdict={c.get('verdict')} "
                  f"missing={c.get('missing')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
