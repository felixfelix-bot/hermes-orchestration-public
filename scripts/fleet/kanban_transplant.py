#!/usr/bin/env python3
"""Idempotently transplant selected kanban cards from this board to a fleet peer.

Why a script and not an Ansible role: the transplant is a **one-shot, target-
introspective** operation. It must (a) read the source board's SQLite locally,
(b) ask the target for its *live* headroom, (c) create cards through the
target's own Hermes CLI, and (d) compare the target's *observed* post-state
against the plan. Ansible can do (a)/(c) but its natural reporting channel is
its own `PLAY RECAP` — exactly the self-report AGENTS.md forbids as evidence
for an IaC change. A script returns a machine-readable observation taken from
the target and non-zero-exits on mismatch, which is what the 6th gate wants.
The role-based alternative (an inventory + `community.general` tasks) is
documented in docs/kanban-transplant.md; the shared decision is the seam.

Access is config-driven, never hardcoded: peers are resolved from
``~/.hermes/bot/fleet.json`` (name -> user/key/hosts). Point at a peer by name
with ``--target node-e``; an explicit ``--target-host``/``--target-user`` still
works for an ad-hoc host, and ``--identity`` overrides the fleet key.

The post-condition read-back is taken **from the target** by the shipped
remote helper (``kanban_transplant_remote.py``), never synthesised locally.

Usage:
  python3 scripts/fleet/kanban_transplant.py contextvm-services t_e2a7400c \
      --target node-e --dry-run
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REMOTE_HELPER = HERE / "kanban_transplant_remote.py"
FLEET_JSON = Path(os.path.expanduser("~/.hermes/bot/fleet.json"))


# ---------------------------------------------------------------------------
# Shell access to the target
# ---------------------------------------------------------------------------
class Target:
    """SSH seam. Injectable for tests — CI never needs a peer."""

    def __init__(self, host: str, user: str | None = None, key: str | None = None):
        self.host = host
        self.user = user
        self.key = key

    def _ssh(self) -> list[str]:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
        if self.key:
            cmd += ["-o", "IdentitiesOnly=yes", "-i", os.path.expanduser(self.key)]
        return cmd + [f"{self.user}@{self.host}" if self.user else self.host]

    def run(self, command: str, stdin: str | None = None) -> str:
        result = subprocess.run(self._ssh() + [command], text=True,
                                input=stdin, capture_output=True)
        if result.returncode:
            detail = (result.stderr or "").strip() or (result.stdout or "").strip()
            raise RuntimeError(f"target command failed ({result.returncode}): "
                               f"{detail[:500]}")
        return result.stdout

    def _bootstrap(self) -> str:
        """A shell-safe python -c that execs the shipped helper.

        The helper source is inlined as base64 (kept out of shell quoting
        entirely); the JSON plan then arrives on stdin, so nothing large or
        quoting-sensitive ever rides on the SSH command line.
        """
        helper_b64 = base64.b64encode(_helper_source().encode()).decode()
        code = ("import base64;"
                "exec(compile(base64.b64decode(%r).decode(),"
                "'kanban_transplant_remote','exec'))" % helper_b64)
        return shlex.quote(code)

    def probe(self) -> dict[str, Any]:
        """Live headroom/load/home, read from the target."""
        out = self.run(f"python3 -c {self._bootstrap()} --probe")
        return json.loads(out.strip().splitlines()[-1])

    def apply_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ship the plan to the target and return its observed post-state."""
        return self._run_plan(payload, "--apply")

    def rollback_plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Ship the plan to the target and have it undo the transplant."""
        return self._run_plan(payload, "--rollback")

    def _run_plan(self, payload: dict[str, Any], mode: str) -> dict[str, Any]:
        blob = base64.b64encode(json.dumps(payload).encode()).decode()
        out = self.run(f"python3 -c {self._bootstrap()} {mode}", stdin=blob)
        return json.loads(out.strip().splitlines()[-1])


def _helper_source() -> str:
    return REMOTE_HELPER.read_text()


def resolve_peer(name: str, fleet_json: Path = FLEET_JSON) -> dict[str, Any]:
    """Resolve a peer by name from the fleet config (source of truth)."""
    data = json.loads(fleet_json.read_text())
    for peer in data.get("peers", []):
        if peer.get("name") == name:
            hosts = peer.get("hosts") or []
            if not hosts:
                raise ValueError(f"peer '{name}' has no hosts in {fleet_json}")
            return {"name": name, "host": hosts[0], "user": peer.get("user"),
                    "key": peer.get("key"),
                    "max_load_per_cpu": (data.get("caps") or {}).get("max_load_per_cpu")}
    raise ValueError(f"unknown peer '{name}' (see {fleet_json})")


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------
@dataclass
class Card:
    id: str
    title: str
    body: str
    assignee: str
    status: str
    priority: int | None
    workspace_path: str
    branch_name: str
    repo_url: str
    repo_name: str


@dataclass
class Plan:
    board: str
    cards: list[Card]
    target_name: str

    def to_dict(self) -> dict[str, Any]:
        return {"board": self.board, "target": self.target_name,
                "cards": [asdict(c) for c in self.cards],
                "steps": self.preview_steps()}

    def payload(self, home: str) -> dict[str, Any]:
        """The plan as sent to the target (target-local paths only)."""
        return {
            "board": self.board,
            "home": home,
            "cards": [
                {"id": c.id, "title": c.title, "body": c.body,
                 "assignee": c.assignee, "status": c.status,
                 "priority": c.priority, "branch_name": c.branch_name,
                 "repo_url": c.repo_url, "repo_name": c.repo_name,
                 "board": self.board}
                for c in self.cards
            ],
        }

    def preview_steps(self, home: str = "~", board_existed: bool = False,
                      repos: dict[str, bool] | None = None) -> list[str]:
        steps = ["probe target headroom/load; refuse if not idle"]
        if not board_existed:
            steps.append(f"hermes kanban boards create {self.board} (only when absent)")
        for c in self.cards:
            steps.append(f"git clone <{c.repo_name} url> ~/repos/{c.repo_name} "
                         "(only when absent; refuse dirty existing tree)")
        for c in self.cards:
            steps.append(f"create card '{c.title[:40]}' with workspace "
                         f"{home}/repos/{c.repo_name}/.worktrees/{c.id} "
                         f"(idempotency key transplant:{c.id})")
        steps.append("ensure the assignee worker profile exists on the target")
        steps.append("read the post-condition back FROM the target; fail on mismatch")
        return steps

    def execute(self, target: Target, dry_run: bool = False,
                require_idle: bool = True,
                max_load_per_cpu: float | None = None) -> dict[str, Any] | None:
        probe = target.probe()
        home = probe.get("home") or "~"
        if dry_run:
            print(json.dumps({"board": self.board, "target": self.target_name,
                              "target_live": {k: probe[k] for k in
                                              ("load", "cpus", "load_per_cpu")},
                              "steps": self.preview_steps(home)},
                             indent=2))
            return None
        limit = max_load_per_cpu if max_load_per_cpu is not None else 0.75
        # The refusal must key off the CAP, not the probe's hardcoded `idle`
        # flag: `caps.max_load_per_cpu` can be stricter than the remote probe's
        # own 0.75 threshold, and conditioning on `idle` would make any cap
        # below 0.75 unfirable (the configured limit would silently loosen).
        if require_idle and probe.get("load_per_cpu", 0.0) >= limit:
            raise RuntimeError(
                f"target is not idle: load/cpu {probe['load_per_cpu']:.2f} >= "
                f"{limit}. Refusing to overcommit; pick another peer.")
        payload = self.payload(home)
        result = target.apply_plan(payload)
        _assert_postcondition(result, self.cards, home)
        return result

    def rollback(self, target: Target, force: bool = False) -> dict[str, Any]:
        """Undo the transplant on the target and verify no card survived."""
        probe = target.probe()
        home = probe.get("home") or "~"
        payload = self.payload(home)
        payload["force"] = force
        result = target.rollback_plan(payload)
        # A card we deliberately skipped (a live worker owns it) is a reported
        # outcome, not a failure. A survivor we did NOT choose to skip means the
        # removal silently failed — that is fatal.
        skipped = {s.get("source_id") for s in result.get("skipped", [])}
        unexpected = [s for s in result.get("survivors", [])
                      if s.get("source_id") not in skipped]
        if unexpected:
            raise RuntimeError(
                f"rollback incomplete: cards still present on the target: "
                f"{unexpected} (removal did not take effect)")
        return result


# Status is NOT a transplantable property. Cards are admitted through the
# target's own pipeline: its urgency gate stamps `soon`, price-hold may park the
# card in `scheduled`, and the dispatcher then moves it. Observed on the live
# run: a source card at `done` lands as `ready`; the 2026-10-09 transplant of a
# `triage` card came back `blocked`. So we do NOT require equality with the
# source status. We require the observed status to be one the target actually
# uses (garbage still fails), and we ALWAYS record the source->target drift so
# the operator sees it rather than having it silently swallowed.
KNOWN_STATUSES = frozenset({
    "triage", "todo", "ready", "scheduled", "running", "review", "blocked",
    "done", "archived",
})


def _assert_postcondition(result: dict[str, Any], cards: list[Card],
                          home: str) -> None:
    """Compare the OBSERVED (target) post-state against the plan, loudly."""
    if result.get("board") in (None, ""):
        raise RuntimeError("post-condition mismatch: no board reported by target")
    if result.get("target_home") not in (None, home):
        raise RuntimeError(
            f"post-condition mismatch: target reports home {result['target_home']!r}, "
            f"expected {home!r} (origin home leaked?)")
    observed = {o["source_id"]: o for o in result.get("observed", [])}
    if set(observed) != {c.id for c in cards}:
        raise RuntimeError(
            f"post-condition mismatch: target reported cards {sorted(observed)} "
            f"for plan {sorted(c.id for c in cards)}")
    for c in cards:
        obs = observed[c.id]
        # Deterministic fields must match exactly: what we asserted about the
        # card's identity on the target, plus the branch we asked for.
        want = {"assignee": c.assignee,
                "workspace_path": f"{home}/repos/{c.repo_name}/.worktrees/{c.id}"}
        got = {k: obs.get(k) for k in want}
        if got != want:
            raise RuntimeError(
                f"post-condition mismatch for {c.id}: observed {got} != plan {want}")
        if obs.get("branch_name") not in (None, c.branch_name):
            raise RuntimeError(
                f"post-condition mismatch for {c.id}: observed branch "
                f"{obs.get('branch_name')!r} != plan {c.branch_name!r}")
        # Status: target-owned, but must be a real status and drift is reported.
        status = obs.get("status")
        if status not in KNOWN_STATUSES:
            raise RuntimeError(
                f"post-condition mismatch for {c.id}: observed status "
                f"{status!r} is not a status the target uses {sorted(KNOWN_STATUSES)}")
        if status != c.status:
            obs["status_drift"] = {"source": c.status, "target": status}


def build_plan(board: str, cards: list[Card], target_name: str) -> Plan:
    """Normalise each card to its target-local workspace form.

    The origin's workspace path is dropped here so it can never reach the
    target; the payload and preview both read the normalised value.
    """
    for card in cards:
        card.workspace_path = (f"~/repos/{card.repo_name}/.worktrees/{card.id}")
    return Plan(board, cards, target_name)


# ---------------------------------------------------------------------------
# Source read
# ---------------------------------------------------------------------------
def load_cards(board: str, ids: list[str], db_root: Path | None = None) -> list[Card]:
    root = db_root or Path.home() / ".hermes" / "kanban" / "boards"
    db = root / board / "kanban.db"
    if not db.exists():
        raise ValueError(f"source board DB not found: {db}")
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        rows = [con.execute("select * from tasks where id=?", (i,)).fetchone()
                for i in ids]
    finally:
        con.close()
    if any(r is None for r in rows):
        missing = [i for i, r in zip(ids, rows) if r is None]
        raise ValueError(f"cards absent from source board: {missing}")
    cards = []
    for r in rows:
        workspace = r["workspace_path"] or ""
        repo, repo_dir = _derive_repo(Path(workspace), r["id"], board)
        # URL preference: the real checkout's origin, else the derived repo
        # name. When the workspace carried no repo at all (a scratch task) the
        # repo is the card id, so fall back to the board slug — never a bogus
        # `github.com/<card-id>.git`.
        slug = repo if repo != r["id"] else board
        url = _repo_url(repo_dir) or f"https://github.com/{slug}.git"
        cards.append(Card(
            id=r["id"], title=r["title"], body=r["body"] or "",
            assignee=r["assignee"] or "worker-base", status=r["status"],
            priority=r["priority"],
            workspace_path=workspace,
            branch_name=r["branch_name"] or f"wt/{r['id']}",
            repo_url=url, repo_name=repo))
    return cards


def _derive_repo(workspace: Path, card_id: str, board: str) -> tuple[str, Path | None]:
    """Find the repo name and checkout dir behind a card's workspace path.

    Workspace shapes seen in the fleet: ``~/worktrees/<name>`` (the worktree
    itself, no repo dir), ``<repo>/.worktrees/<card>``, and the scratch dir
    ``~/.hermes/kanban/boards/<board>/workspaces/<card>``. When no repo dir
    can be found we fall back to the card id, and callers fall back to the
    board slug for the URL — never a bogus ``github.com/<card-id>.git``.
    """
    parts = workspace.parts
    if ".worktrees" in parts:
        idx = parts.index(".worktrees")
        repo = parts[idx - 1]
        return repo, Path(*parts[:idx])
    for marker in ("worktrees", "repos"):
        if marker in parts:
            idx = parts.index(marker)
            if idx + 1 < len(parts):
                return parts[idx + 1], None
    return card_id, None


def _repo_url(repo_dir: Path | None) -> str | None:
    if repo_dir is None:
        return None
    try:
        return subprocess.check_output(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            text=True, stderr=subprocess.DEVNULL).strip() or None
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _resolve_target(args) -> dict[str, Any]:
    if args.target:
        return resolve_peer(args.target)
    if not args.target_host:
        raise SystemExit("pass --target <peer-name> (from fleet.json) "
                         "or --target-host/--target-user")
    return {"name": args.target_host, "host": args.target_host,
            "user": args.target_user, "key": args.identity}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("board")
    ap.add_argument("card_ids", nargs="+")
    ap.add_argument("--target", help="fleet.json peer name, e.g. node-e")
    ap.add_argument("--target-host")
    ap.add_argument("--target-user")
    ap.add_argument("--identity")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", action="store_true",
                    help="undo the transplant on the target (archive+purge the "
                         "cards, remove the clone) and verify nothing survived")
    ap.add_argument("--force", action="store_true",
                    help="with --rollback: also act on cards a live worker owns")
    ap.add_argument("--allow-busy", action="store_true",
                    help="skip the idle refusal (never do this in a batch)")
    args = ap.parse_args()

    peer = _resolve_target(args)
    target = Target(peer["host"], peer.get("user"),
                    args.identity or peer.get("key"))
    plan = build_plan(args.board, load_cards(args.board, args.card_ids),
                      peer["name"])
    if args.rollback:
        result = plan.rollback(target, args.force)
    else:
        result = plan.execute(target, args.dry_run,
                              require_idle=not args.allow_busy,
                              max_load_per_cpu=peer.get("max_load_per_cpu"))
    if result is not None:
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        raise SystemExit(3)
