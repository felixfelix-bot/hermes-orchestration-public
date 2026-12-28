#!/usr/bin/env python3
"""apply_board_flags.py — apply canonical board flags from state/fleet/board_flags.json.

Config-as-code for board-level behaviour the dispatcher reads from ``board.json``
(e.g. ``no_llm_dispatch``: never spawn an LLM worker for this board — its work is
deterministic tooling, not LLM work). Idempotent.

MANAGED-FLAG CLEARING (2026-10-16): the map may declare ``_managed_flags`` (a
list). For every board, a managed flag that is ABSENT from that board's entry
(or set to ``null``) is REMOVED from ``board.json``. Without this, deleting a
flag from the map never converged the live board — e.g. the balloon board kept a
stale ``no_llm_dispatch: true`` after it was dropped from the map, silently
blocking dispatch. Set ``_managed_flags: []`` (or omit) to disable clearing.

Usage:
  apply_board_flags.py [--map PATH] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS_ROOT = HERMES / "kanban" / "boards"
DEFAULT_MAP = Path(__file__).resolve().parent.parent.parent / "state" / "fleet" / "board_flags.json"


def _board_dirs(mapping: dict) -> list[str]:
    """Every board named in the map, plus only those (clearing is scoped to the
    boards the map knows about, so an unrelated board is never touched)."""
    return sorted(b for b, v in mapping.items()
                  if not b.startswith("_") and isinstance(v, dict))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--map", default=str(DEFAULT_MAP))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    mapping = json.loads(Path(args.map).read_text())
    if not isinstance(mapping, dict):
        print(f"bad map (not an object): {args.map}", file=sys.stderr)
        return 2

    # Validate the ownership declaration BEFORE any board write. Default only
    # when the key is ABSENT; an explicitly present falsy value (null/false/0/
    # ""/{}) is malformed and must be rejected — `or []` would silently accept
    # it (review R3, 2026-10-16).
    if "_managed_flags" in mapping:
        managed_raw = mapping["_managed_flags"]
        if not isinstance(managed_raw, list) or any(not isinstance(m, str) for m in managed_raw):
            print("bad map: _managed_flags must be a list of strings", file=sys.stderr)
            return 2
        managed = set(managed_raw)
    else:
        managed = set()

    changed = missing = 0
    for board in _board_dirs(mapping):
        flags = mapping[board]
        bj = BOARDS_ROOT / board / "board.json"
        if not bj.exists():
            missing += 1
            continue
        try:
            cfg = json.loads(bj.read_text())
        except Exception as exc:  # noqa: BLE001
            print(f"skip {board}: {exc}", file=sys.stderr)
            continue
        before = json.dumps(cfg, sort_keys=True)
        # Set every declared flag. A null value REMOVES the key ONLY when it is
        # a MANAGED flag; for an unmanaged key null keeps the previous
        # assignment semantics (sets null) — clearing is not a way to delete
        # arbitrary keys (review R2, 2026-10-16).
        for k, v in flags.items():
            if k.startswith("_"):
                continue
            if v is None and k in managed:
                cfg.pop(k, None)
            else:
                cfg[k] = v
        # Clear every managed flag that is absent from this board's entry.
        for k in managed:
            if k not in flags:
                cfg.pop(k, None)
        if json.dumps(cfg, sort_keys=True) == before:
            continue
        if not args.dry_run:
            bj.write_text(json.dumps(cfg, indent=2) + "\n")
        changed += 1
        print(f"{'[dry] ' if args.dry_run else ''}set {board} flags {flags}")
    print(f"applied={changed} missing_boards={missing} map={args.map}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
