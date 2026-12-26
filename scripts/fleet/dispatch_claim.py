#!/usr/bin/env python3
"""dispatch_claim.py — cross-node dispatch claim (ADR-013 / Phase 9.2).

The fork's dispatcher calls this before spawning a worker (via
``KANBAN_SPAWN_CLAIM_CMD='python3 ~/.hermes/scripts/dispatch_claim.py --board {board} --task {task_id}'``).
Exit 0 = this node won the claim (spawn); non-zero = a peer holds it (skip).

Wraps ``kanban_git.py claim`` so the decision is atomic at the shared git
claim store (per-task file + TTL) and mirrored to the fleet ownership ledger.

Usage:
  dispatch_claim.py --board B --task T [--node N] [--ttl S]
  dispatch_claim.py --board B --task T --release
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kanban_git as kg  # noqa: E402


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", required=True)
    ap.add_argument("--task", required=True)
    ap.add_argument("--node", default=os.environ.get("FLEET_NODE", ""))
    ap.add_argument("--ttl", type=int, default=kg.DEFAULT_CLAIM_TTL)
    ap.add_argument("--release", action="store_true")
    args = ap.parse_args(argv)

    cfg = kg.load_config()
    repo = cfg["repo"]
    if args.release:
        key = f"{args.board}__{args.task}"
        f = repo / "claims" / f"{key}.json"
        try:
            f.unlink()
            return 0
        except OSError:
            return 0
    if not args.node:
        # fail-open at the CLI too: without a node id we cannot claim, so allow
        # (the fork guard is fail-open by design).
        print("dispatch_claim: no node id; allowing", file=sys.stderr)
        return 0
    won = kg.claim(repo, args.board, args.task, args.node, args.ttl)
    print("won" if won else "lost")
    return 0 if won else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
