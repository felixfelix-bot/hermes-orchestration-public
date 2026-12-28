#!/usr/bin/env python3
"""Guard: every review target's board MUST exist (config-as-code).

2026-10-16 (pr/balloon-review-board): the balloon review target pointed its
`review_board`/`fix_board` at `balloon-fresh` — a board that does NOT exist (the
board is `balloon`). `plebeian-review-detector.py:285-290` does
`kanban --board <review_board> ls`; when that fails it prints
"cannot read the <board> listing … assuming a card exists" and returns without
creating a card. So the balloon board's PR reviews were silently never enqueued
(PRs #150+), stalling the balloon work.

This test makes a phantom board a hard error: each target's `review_board` and
`fix_board` must have a `config/desired/kanban/boards/<board>.json` definition.

RED before the fix; GREEN after.
"""
from __future__ import annotations

import json
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TARGETS = REPO / "state" / "fleet" / "review_targets.json"
BOARDS_DIR = REPO / "config" / "desired" / "kanban" / "boards"


def _targets() -> dict:
    return json.loads(TARGETS.read_text())["targets"]


def _known_boards() -> set[str]:
    return {p.stem for p in BOARDS_DIR.glob("*.json")}


def test_all_review_and_fix_boards_exist():
    boards = _known_boards()
    assert boards, f"no board definitions found under {BOARDS_DIR}"
    offenders = []
    for name, cfg in _targets().items():
        for field in ("review_board", "fix_board"):
            b = cfg.get(field)
            if b and b not in boards:
                offenders.append(f"{name}.{field}={b!r}")
    assert not offenders, (
        "review target(s) point at a non-existent kanban board; the review "
        "detector will silently create NO cards for them: " + ", ".join(offenders))


def test_balloon_target_uses_the_existing_board_and_is_spatial():
    t = _targets()["balloon-fresh"]
    assert t["review_board"] == "balloon", t["review_board"]
    assert t["fix_board"] == "balloon", t["fix_board"]
    # The circuit-board routing decision must survive this change.
    assert t["review_task"] == "spatial_review", t.get("review_task")


if __name__ == "__main__":
    test_all_review_and_fix_boards_exist()
    test_balloon_target_uses_the_existing_board_and_is_spatial()
    print("review target boards: OK")
