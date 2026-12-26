#!/usr/bin/env python3
"""Target-side helper for ``kanban_transplant.py``.

This module is executed **on the target peer**, never on the controller. The
controller ships it (base64) and feeds it a JSON plan on stdin; it performs the
idempotent mutation and prints a JSON *observation* read back from the target's
own kanban CLI. The controller compares that observation against its plan and
fails on mismatch — it never re-derives observed values locally.

All target-touching logic lives here, behind ``call``/``path_exists``/
``path_dirty`` seams, so it is unit-testable against a real local board in CI
with no SSH and no peer.

Exit codes: 0 ok, 2 refused (a precondition failed), 1 unexpected error.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time


class Refused(Exception):
    """A precondition failed; nothing further was mutated."""


# ---------------------------------------------------------------------------
# Pure planning / comparison helpers
# ---------------------------------------------------------------------------
HERMES_CANDIDATES = (
    "~/.local/bin/hermes",
    "~/.hermes/hermes-agent/venv/bin/hermes",
    "/usr/local/bin/hermes",
)


def hermes_argv() -> list[str]:
    """Resolve the target's Hermes CLI without assuming a PATH layout."""
    found = shutil.which("hermes")
    if found:
        return [found]
    for cand in HERMES_CANDIDATES:
        expanded = os.path.expanduser(cand)
        if os.path.exists(expanded):
            return [expanded]
    raise Refused("no hermes CLI on the target")


def parse_json_stream(stdout: str):
    """Parse stdout that may carry a preamble before the JSON document."""
    text = stdout.strip()
    if not text:
        raise Refused("empty CLI output")
    try:
        return json.loads(text)
    except ValueError:
        pass
    # The CLI prints informational lines before the JSON body; try each
    # candidate document position and take the first that parses.
    starts = sorted(i for i in (text.find("{"), text.find("[")) if i >= 0)
    for start in starts:
        try:
            return json.loads(text[start:])
        except ValueError:
            continue
    raise Refused("no JSON document in CLI output: %r" % text[:200])


def repo_name_of(card: dict) -> str:
    return card["repo_name"]


def workspace_for(card: dict, home: str) -> str:
    """The workspace path the card must carry ON THE TARGET.

    Built only from the target's own home and the card's *source* id, so an
    origin-host home can never reach this string.
    """
    return "%s/repos/%s/.worktrees/%s" % (home, repo_name_of(card), card["id"])


def idempotency_key(card: dict) -> str:
    return "transplant:" + card["id"]


def repo_probe(plan: dict, path_exists, path_dirty) -> dict:
    """Per-repo presence/dirtiness on the target (read-only)."""
    home = plan["home"]
    state: dict[str, dict] = {}
    for card in plan["cards"]:
        name = repo_name_of(card)
        if name in state:
            continue
        path = "%s/repos/%s" % (home, name)
        if not path_exists(path):
            state[name] = {"exists": False, "dirty": False, "path": path}
        else:
            state[name] = {"exists": True, "dirty": bool(path_dirty(path)),
                           "path": path}
    return state


def assert_clean(repo_state: dict) -> None:
    """Refuse BEFORE any mutation: a dirty tree is fatal, not a warning."""
    for name, st in sorted(repo_state.items()):
        if st["exists"] and st["dirty"]:
            raise Refused(
                "refusing to touch an existing dirty tree: %s "
                "(resolve or remove it on the target, then re-run)" % st["path"])


def card_actions(*, board_exists: bool, repo_state: dict, existing: dict,
                 card: dict, home: str) -> list[str]:
    """Pure decision: the ordered actions needed for one card."""
    name = repo_name_of(card)
    actions = []
    if not repo_state[name]["exists"]:
        actions.append("git clone %s -> %s" % (card["repo_url"], repo_state[name]["path"]))
    if not board_exists:
        actions.append("boards create %s" % card["board"])
    if card["id"] in existing:
        actions.append("reuse card %s (already present)" % existing[card["id"]])
    else:
        actions.append("create card with workspace %s" % workspace_for(card, home))
    return actions


def plan_actions(plan: dict, board_exists: bool, repo_state: dict,
                 existing: dict) -> list[str]:
    """The full ordered action list, for ``--dry-run`` and for ``apply``."""
    actions = ["probe target headroom/load; refuse if not idle"]
    if not board_exists:
        actions.append("boards create %s" % plan["board"])
    for name in sorted(repo_state):
        if not repo_state[name]["exists"]:
            actions.append("git clone <%s's url> -> %s" % (name, repo_state[name]["path"]))
    for card in plan["cards"]:
        if card["id"] in existing:
            actions.append("reuse card %s (already present)" % existing[card["id"]])
        else:
            actions.append("create card with workspace %s"
                           % workspace_for(card, plan["home"]))
    actions.append("read the post-condition back from the target; fail on mismatch")
    return actions


# ---------------------------------------------------------------------------
# Target CLI wrappers
# ---------------------------------------------------------------------------
def _cli(call, *args) -> str:
    return call(list(args))


def load_board_cards(call, board: str) -> list[dict]:
    out = _cli(call, "kanban", "--board", board, "list", "--json")
    data = parse_json_stream(out)
    if isinstance(data, dict):
        data = data.get("tasks", [])
    return [t for t in data if isinstance(t, dict)]


def board_exists(call, board: str) -> bool:
    for line in _cli(call, "kanban", "boards", "list").splitlines():
        parts = line.split()
        if parts and parts[0] == board:
            return True
    return False


def find_existing(call, board: str, card: dict) -> str | None:
    """Find a card this tool already transplanted (idempotency)."""
    key = idempotency_key(card)
    workspace = workspace_for(card, os.path.expanduser("~"))
    for t in load_board_cards(call, board):
        if t.get("idempotency_key") == key:
            return t["id"]
    # Fallback for CLIs that do not surface idempotency_key in `list --json`:
    # the workspace path we would have created is itself a unique fingerprint.
    for t in load_board_cards(call, board):
        if (t.get("workspace_path") or "").endswith("/.worktrees/" + card["id"]):
            return t["id"]
    return None


def build_card(call, board: str, card: dict, home: str) -> str:
    before = {t.get("id") for t in load_board_cards(call, board)}
    out = _cli(
        call,
        "kanban", "--board", board, "create", card["title"],
        "--body", card.get("body") or "",
        "--assignee", card["assignee"],
        "--priority", str(card.get("priority") or 0),
        "--workspace", "worktree:" + workspace_for(card, home),
        "--branch", card.get("branch_name") or ("wt/" + card["id"]),
        "--idempotency-key", idempotency_key(card),
        "--json",
    )
    data = parse_json_stream(out)
    tid = data.get("id") if isinstance(data, dict) else None
    if tid:
        return tid
    new = {t.get("id") for t in load_board_cards(call, board)} - before
    if len(new) != 1:
        raise Refused("could not determine the created card id (new=%s)" % new)
    return str(new.pop())


def observe(call, board: str, target_id: str) -> dict:
    """Read the post-condition back FROM THE TARGET (never synthesised)."""
    out = _cli(call, "kanban", "--board", board, "show", target_id, "--json")
    data = parse_json_stream(out)
    task = data.get("task", data) if isinstance(data, dict) else {}
    return {
        "status": task.get("status"),
        "assignee": task.get("assignee"),
        "workspace_path": task.get("workspace_path"),
        "branch_name": task.get("branch_name"),
        "claim_expires": task.get("claim_expires"),
        "worker_pid": task.get("worker_pid"),
    }


def ensure_worker_profiles(plan: dict, path_exists) -> None:
    """Refuse if the target lacks a profile able to run any named card."""
    for card in plan["cards"]:
        profile = "%s/.hermes/profiles/%s" % (plan["home"], card["assignee"])
        if not path_exists(profile):
            raise Refused("missing worker profile on target: %s (%s)"
                          % (card["assignee"], profile))


def card_status(call, board: str, target_id: str) -> str | None:
    return observe(call, board, target_id).get("status")


# A card in one of these states MAY be owned by a live worker. The status label
# alone is not proof: a worker can die and leave a stale `running` row (observed
# live on 2026-10-11 — the peer's dispatcher had claimed a card, the worker pid
# was gone, and the status still read `running`). So liveness is judged from the
# claim: an UNEXPIRED claim is live, an expired one is reclaimable.
LIVE_STATUSES = frozenset({"running", "review"})


def claim_is_live(call, board: str, target_id: str) -> bool:
    """True when a worker holds an UNEXPIRED claim on this card."""
    obs = observe(call, board, target_id)
    if obs.get("status") not in LIVE_STATUSES:
        return False
    expires = obs.get("claim_expires")
    if not expires:
        # no expiry recorded: fall back to the status label rather than
        # treating a claimed card as safe to delete
        return True
    try:
        return float(expires) > time.time()
    except (TypeError, ValueError):
        return True


def rollback(plan: dict, call, path_exists, path_dirty, force: bool = False) -> dict:
    """Undo a transplant ON THE TARGET, and read the result back.

    Order matters: the card is archived and purged FIRST (so nothing is
    dispatched into the workspace), then the clone is removed only if it is
    clean and no remaining card on the board still points into it.
    """
    force = force or bool(plan.get("force"))
    home, board = plan["home"], plan["board"]
    removed_cards, skipped, removed_repos, kept_repos = [], [], [], []

    for card in plan["cards"]:
        target_id = find_existing(call, board, card)
        if target_id is None:
            skipped.append({"source_id": card["id"], "reason": "no card on target"})
            continue
        if claim_is_live(call, board, target_id) and not force:
            skipped.append({"source_id": card["id"], "target_id": target_id,
                            "reason": "a live worker holds an unexpired claim on "
                                      "this card — use --force only if you know "
                                      "the worker is gone"})
            continue
        # archive, then permanently purge (the CLI has no `delete`)
        _cli(call, "kanban", "--board", board, "archive", target_id)
        _cli(call, "kanban", "--board", board, "archive", "--rm", target_id)
        removed_cards.append({"source_id": card["id"], "target_id": target_id})

    # Which repos may still be needed by OTHER cards on this board?
    still_referenced = set()
    for t in load_board_cards(call, board):
        ws = t.get("workspace_path") or ""
        if "/repos/" in ws:
            still_referenced.add(ws.split("/repos/", 1)[1].split("/", 1)[0])

    for card in plan["cards"]:
        name = repo_name_of(card)
        path = "%s/repos/%s" % (home, name)
        if not path_exists(path):
            continue
        if name in still_referenced:
            kept_repos.append({"repo": name, "path": path,
                               "reason": "still referenced by another card on "
                                         "the board"})
            continue
        if path_dirty(path) and not force:
            kept_repos.append({"repo": name, "path": path,
                               "reason": "tree is dirty — preserving it rather "
                                         "than destroying unrelated work"})
            continue
        _cli(call, "rm", "-rf", "--", path)
        removed_repos.append({"repo": name, "path": path})

    # Read the rollback back from the target: no card may survive.
    survivors = []
    for card in plan["cards"]:
        found = find_existing(call, board, card)
        if found:
            survivors.append({"source_id": card["id"], "target_id": found})
    return {"board": board, "target_home": home,
            "board_existed": board_exists(call, board),
            "removed_cards": removed_cards, "removed_repos": removed_repos,
            "kept_repos": kept_repos, "skipped": skipped, "survivors": survivors}


def apply(plan: dict, call, path_exists, path_dirty) -> dict:
    """Mutate the target idempotently and return the observed post-state."""
    home = plan["home"]
    board = plan["board"]

    ensure_worker_profiles(plan, path_exists)
    repo_state = repo_probe(plan, path_exists, path_dirty)
    assert_clean(repo_state)                       # before ANY mutation

    for card in plan["cards"]:
        name = repo_name_of(card)
        if repo_state[name]["exists"]:
            continue
        _cli(call, "git", "clone", card["repo_url"], repo_state[name]["path"])
        repo_state[name]["exists"] = True

    have_board = board_exists(call, board)
    if not have_board:
        _cli(call, "kanban", "boards", "create", board)

    existing: dict[str, str] = {}
    for card in plan["cards"]:
        found = find_existing(call, board, card)
        if found:
            existing[card["id"]] = found

    observed = []
    for card in plan["cards"]:
        target_id = existing.get(card["id"]) or build_card(call, board, card, home)
        existing[card["id"]] = target_id
        obs = observe(call, board, target_id)
        obs.update({
            "source_id": card["id"],
            "target_id": target_id,
            "expected": {
                "status": card["status"],
                "assignee": card["assignee"],
                "workspace_path": workspace_for(card, home),
            },
        })
        observed.append(obs)
    return {
        "board": board,
        "target_home": home,
        "board_existed": have_board,
        "actions": plan_actions(plan, have_board, repo_state, existing),
        "repos": {k: {"path": v["path"], "existed": v["exists"]}
                  for k, v in repo_state.items()},
        "observed": observed,
    }


# ---------------------------------------------------------------------------
# Real-target bindings
# ---------------------------------------------------------------------------
# Env vars that pin the CLI to a specific board/DB/task. They OVERRIDE the
# `--board` flag, so a target whose dispatcher environment leaks them would
# silently write the transplanted cards into the wrong board. Scrub them so the
# board we name is the board we touch.
BOARD_PINNING_ENV = (
    "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK",
    "HERMES_KANBAN_WORKSPACE", "HERMES_KANBAN_RUN_ID",
    "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_BRANCH",
    "HERMES_KANBAN_WORKSPACES_ROOT",
)


def real_call(argv: list[str]) -> str:
    """Run a command on the target. ``kanban`` args go through the target's CLI."""
    env = dict(os.environ, HERMES_URGENCY_EXEMPT="1")
    for var in BOARD_PINNING_ENV:
        env.pop(var, None)
    cmd = hermes_argv() + argv if argv[:1] == ["kanban"] else argv
    proc = subprocess.run(cmd, text=True, capture_output=True, env=env)
    if proc.returncode:
        raise Refused("command failed %s: %s" % (argv, proc.stderr.strip()))
    return proc.stdout


def real_path_exists(path: str) -> bool:
    return os.path.exists(path)


def real_path_dirty(path: str) -> bool:
    proc = subprocess.run(["git", "-C", path, "status", "--porcelain"],
                          text=True, capture_output=True)
    if proc.returncode:
        raise Refused("not a git work tree: %s" % path)
    return bool(proc.stdout.strip())


def probe_target() -> dict:
    load = os.getloadavg()[0]
    cpus = os.cpu_count() or 1
    return {"load": load, "cpus": cpus, "load_per_cpu": load / cpus,
            "idle": (load / cpus) < 0.75, "home": os.path.expanduser("~")}


def main(argv: list[str]) -> int:
    try:
        if argv and argv[0] == "--probe":
            print(json.dumps(probe_target()))
            return 0
        mode = argv[0] if argv and argv[0].startswith("--") else "--apply"
        raw = sys.stdin.read()
        plan = json.loads(base64.b64decode(raw).decode())
        fn = {"--rollback": rollback, "--apply": apply}.get(mode)
        if fn is None:
            raise Refused("unknown mode %r (use --apply or --rollback)" % mode)
        print(json.dumps(fn(plan, real_call, real_path_exists, real_path_dirty)))
        return 0
    except Refused as exc:
        print(json.dumps({"error": str(exc), "refused": True}), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - report, never a bare traceback
        print(json.dumps({"error": "%s: %s" % (type(exc).__name__, exc)}),
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
