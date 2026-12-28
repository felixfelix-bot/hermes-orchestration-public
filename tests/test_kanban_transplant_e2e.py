"""End-to-end proof that the remote helper mutates and reads back a REAL board.

The fake-CLI tests prove the logic; this one drives the helper's real
``real_call`` binding (target's own Hermes CLI + SQLite) against a throwaway
board that really exists on this host. It is the same code path the target
runs, so a green run here is real evidence for the read-back — not a stub.
"""
import json
import os
import shutil
import sqlite3
import subprocess

import pytest

from scripts.fleet import kanban_transplant_remote as ktr

HERMES = "/home/fleet/.hermes/hermes-agent/venv/bin/hermes"
BOARD = "probe-transplant-e2e"
HOME = os.path.expanduser("~")


def _hermes(*args):
    env = dict(os.environ, HERMES_URGENCY_EXEMPT="1")
    for var in ktr.BOARD_PINNING_ENV:
        env.pop(var, None)
    return subprocess.run([HERMES] + list(args), text=True, capture_output=True,
                          env=env)


@pytest.fixture
def board():
    _hermes("kanban", "boards", "create", BOARD)
    yield BOARD
    shutil.rmtree(os.path.expanduser(f"~/.hermes/kanban/boards/{BOARD}"),
                  ignore_errors=True)


def _card_payload():
    return {"id": "t_e2e", "title": "e2e probe card", "body": "b",
            "assignee": "worker-base", "status": "ready", "priority": 1,
            "branch_name": "wt/t_e2e", "repo_url": "https://example.invalid/x.git",
            "repo_name": "e2eprobe", "board": BOARD}


@pytest.mark.skipif(not os.path.exists(HERMES), reason="no hermes CLI here")
def test_real_board_apply_observes_from_the_cli(board):
    """First run creates; the OBSERVED values come from the CLI's own JSON."""
    plan = {"board": BOARD, "home": HOME, "cards": [_card_payload()]}

    calls = []

    def call(argv):
        calls.append(argv)
        if argv[:2] == ["git", "clone"]:
            os.makedirs(argv[3], exist_ok=True)   # stand in for the clone
            return ""
        return ktr.real_call(argv)

    def path_exists(p):
        return (os.path.exists(p) or "/.hermes/profiles/" in p
                or p.startswith(HOME + "/repos/e2eprobe"))

    first = ktr.apply(plan, call, path_exists, lambda p: False)
    obs = first["observed"][0]
    assert obs["workspace_path"] == f"{HOME}/repos/e2eprobe/.worktrees/t_e2e"
    assert obs["assignee"] == "worker-base"
    # The target's urgency gate stamps `soon` and its price-hold policy may park
    # the new card in `scheduled`; that is policy, not a transplant failure.
    assert obs["status"] in ("ready", "scheduled")

    # independently read the same board back through the CLI
    shown = json.loads(ktr.real_call(
        ["kanban", "--board", BOARD, "show", obs["target_id"], "--json"]))
    assert shown["task"]["workspace_path"] == obs["workspace_path"]
    # `show --json` does not surface the idempotency key; the DB does. This is
    # also why find_existing() falls back to the workspace-path fingerprint.
    con = sqlite3.connect(os.path.expanduser(
        f"~/.hermes/kanban/boards/{BOARD}/kanban.db"))
    row = con.execute("select idempotency_key from tasks where id=?",
                      (obs["target_id"],)).fetchone()
    con.close()
    assert row and row[0] == "transplant:t_e2e", (
        f"card {obs['target_id']} not found in board {BOARD} — the CLI wrote "
        f"to the wrong board (env board-pinning leak)")

    # second run: no duplicate, no new card
    def ids():
        data = json.loads(ktr.real_call(
            ["kanban", "--board", BOARD, "list", "--json"]))
        data = data.get("tasks", []) if isinstance(data, dict) else data
        return {t["id"] for t in data}

    before = ids()
    second = ktr.apply(plan, call, path_exists, lambda p: False)
    after = ids()
    assert before == after, "second run duplicated the card"
    assert second["observed"][0]["target_id"] == obs["target_id"]
