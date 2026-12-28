#!/usr/bin/env python3
"""pr_side_effect_gate.py — refuse `gh pr create` for retired/stale cards.

A worker card can outlive the project or be parked in the stale queue. Creating
a PR is an external side effect; it must be gated before `gh` runs.

The card is resolved from (in order):

  * ``HERMES_KANBAN_BOARD`` + ``HERMES_KANBAN_TASK`` (gateway workers)
  * ``HERMES_SESSION_ID``:
      ``fleet:<node>:<task>:<lease>``
      ``kanban:<board>:<task>``
  * a scan of every board DB for the task id

No card context means an operator shell: allowed. A card whose project is
archived/paused, whose board is archived, whose status is terminal, or whose
block_kind is ``stale`` is refused with exit 2.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS = HERMES / "kanban" / "boards"
sys.path.insert(0, str(HERMES / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import stale_work_guard as sg  # type: ignore
except Exception:  # pragma: no cover - deploy-order safety
    sg = None


def _session_ids() -> tuple[str, str]:
    """Return (board, task) from the worker environment, or ('', '')."""
    task = (os.environ.get("HERMES_KANBAN_TASK") or "").strip()
    board = (os.environ.get("HERMES_KANBAN_BOARD") or "").strip()
    if task:
        return board, task
    sid = (os.environ.get("HERMES_SESSION_ID") or "").strip()
    if sid.startswith("kanban:"):
        parts = sid.split(":")
        if len(parts) >= 3:
            return parts[1], parts[2]
    if sid.startswith("fleet:"):
        parts = sid.split(":")
        if len(parts) >= 3:
            return "", parts[2]
    return board, task


def _find_board(task_id: str) -> str:
    for db in sorted(BOARDS.glob("*/kanban.db")):
        try:
            import sqlite3
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            row = c.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone()
            c.close()
            if row:
                return db.parent.name
        except Exception:
            continue
    return ""


def check(board: str = "", task: str = "") -> tuple[bool, str]:
    if not (board and task):
        board, task = _session_ids()
        board = board or _find_board(task)
    if not task:
        return True, "no-card-context"
    if not board:
        return True, f"board-not-found:{task}"
    if sg is None:
        return True, "guard-unavailable"
    try:
        allowed, reason = sg.task_gate(
            board, task, allowed_statuses=("ready", "running", "review"))
    except Exception as exc:  # fail open on a guard bug
        return True, f"guard-error:{exc}"
    if not allowed:
        return False, reason
    # Extra project-level policy: a project can forbid new external PRs even
    # while a running card is still allowed to finish local work.
    try:
        projects = sg.load_projects()
        name, cfg = sg.project_for_board(board, projects)
        if cfg and cfg.get("allow_pr_followups") is False:
            return False, f"project_pr_followups_disabled:{name}"
    except Exception:
        pass
    return True, "ok"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--board", default="")
    c.add_argument("--task", default="")
    c.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    allowed, reason = check(args.board, args.task)
    if args.json:
        print(json.dumps({"allowed": allowed, "reason": reason,
                          "board": args.board, "task": args.task}, indent=1))
    elif not allowed:
        print(f"PR SIDE-EFFECT BLOCKED: {reason}", file=sys.stderr)
    return 0 if allowed else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
