#!/usr/bin/env python3
"""task_sizing.py — advisory estimate of the turns a card needs vs its cap.

A single-shot/offload worker is bounded by its profile's ``agent.max_turns``.
When a card's estimated cost exceeds that cap, the worker reliably dies after
verification but before commit/push/PR. This estimates the cost from the card
(SOUL budget formula: ``base[type] + 3*files + 2*tests + 15``) and reports it.

Advisory only — it never blocks dispatch. Use ``--comment`` to post the estimate
onto the card so the manager can split/scope before (re)dispatch.

Usage:
  task_sizing.py --board <b> --task-id <t> [--profiles-dir DIR] [--json] [--comment]
  task_sizing.py --title "..." --body-file FILE [--cap N] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

# SOUL budget formula parameters (state/worker-base/SOUL.md).
BASE = {"coding": 60, "review": 40, "research": 30, "doc": 25}
FILES_COEFF = 3
TEST_COEFF = 2
PUSH_RESERVE = 15
_MAX_FILES = 30  # clamp pathological bodies

_PATH_RE = re.compile(
    r"[A-Za-z0-9_./-]+\.(?:py|sh|bash|go|rs|ts|tsx|js|jsx|mjs|md|json|ya?ml|"
    r"toml|cfg|ini|tf|j2|sql|html|css|scss|rb|java|kt|c|h|cpp|hpp)\b")
_TEST_HINT = re.compile(r"(?:^|/)(?:tests?|spec)/|(?:^|[._-])tests?[._-]|\.spec\.|\.test\.")


def classify(title: str, body: str) -> str:
    """Heuristic task type: review | research | doc | coding."""
    text = f"{title}\n{body}".lower()
    if re.search(r"\b(review|audit|diff|pr #|pull request|findings?)\b", text):
        return "review"
    if re.search(r"\b(research|investigate|measure|benchmark|explore|scan)\b", text):
        return "research"
    if re.search(r"\b(docs?|readme|changelog|document)\b", text):
        return "doc"
    return "coding"


def estimate_files(body: str) -> int:
    """Count unique path-like tokens named in the card body (clamped)."""
    seen = {m.group(0) for m in _PATH_RE.finditer(body or "")}
    return min(len(seen), _MAX_FILES)


def estimate_tests(body: str) -> int:
    """Count unique test-like paths named in the body (clamped)."""
    seen = {m.group(0) for m in _PATH_RE.finditer(body or "")
            if _TEST_HINT.search(m.group(0))}
    return min(len(seen), _MAX_FILES)


def required_turns(kind: str, files: int, tests: int) -> int:
    return (BASE.get(kind, BASE["coding"])
            + FILES_COEFF * files + TEST_COEFF * tests + PUSH_RESERVE)


def assess(title: str, body: str, cap: int | None) -> dict:
    kind = classify(title, body)
    files = estimate_files(body)
    tests = estimate_tests(body)
    required = required_turns(kind, files, tests)
    over = cap is not None and required > cap
    return {
        "kind": kind, "est_files": files, "est_tests": tests,
        "required": required, "cap": cap, "over": over,
        "headroom": (cap - required) if cap is not None else None,
    }


def profile_cap(profile: str, profiles_dir: Path | None = None) -> int | None:
    """Read agent.max_turns from a profile config.yaml, or None."""
    profiles_dir = profiles_dir or Path(os.path.expanduser("~/.hermes/profiles"))
    cfg = profiles_dir / profile / "config.yaml"
    try:
        lines = cfg.read_text().splitlines()
    except OSError:
        return None
    for i, line in enumerate(lines):
        if re.match(r"^agent:\s*(#.*)?$", line):
            for j in range(i + 1, len(lines)):
                if lines[j].strip() and not lines[j][0].isspace():
                    break
                m = re.match(r"^\s+max_turns:\s*(\d+)", lines[j])
                if m:
                    return int(m.group(1))
            break
    return None


def load_task(board: str, task_id: str, boards_dir: Path | None = None) -> dict | None:
    boards_dir = boards_dir or Path(os.path.expanduser("~/.hermes/kanban/boards"))
    db = boards_dir / board / "kanban.db"
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT title, body, assignee FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        con.close()
    except Exception:
        return None
    return dict(row) if row else None


def post_comment(board: str, task_id: str, text: str, hermes_bin: str) -> bool:
    try:
        r = subprocess.run(
            [hermes_bin, "kanban", "--board", board, "comment", task_id,
             "--body", text],
            capture_output=True, text=True, timeout=60)
        return r.returncode == 0
    except Exception:
        return False


def _format(board: str, task_id: str, a: dict) -> str:
    head = f"{board}/{task_id}" if board else "card"
    verdict = "OVER BUDGET" if a["over"] else "ok"
    return (f"sizing[{head}] {verdict}: est ~{a['required']} turns "
            f"({a['kind']}, files={a['est_files']}, tests={a['est_tests']}) "
            f"vs cap={a['cap']}")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--board")
    ap.add_argument("--task-id")
    ap.add_argument("--title", default="")
    ap.add_argument("--body-file")
    ap.add_argument("--cap", type=int)
    ap.add_argument("--profiles-dir")
    ap.add_argument("--hermes-bin",
                    default=str(Path(os.path.expanduser("~/.hermes/hermes-agent/venv/bin/hermes"))))
    ap.add_argument("--comment", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    profiles_dir = Path(args.profiles_dir).expanduser() if args.profiles_dir else None
    title, body, assignee = args.title, "", ""
    if args.board and args.task_id:
        t = load_task(args.board, args.task_id)
        if t is None:
            print(f"sizing: task {args.board}/{args.task_id} not found", file=sys.stderr)
            return 2
        title, body, assignee = t.get("title") or "", t.get("body") or "", t.get("assignee") or ""
    elif args.body_file:
        body = Path(args.body_file).read_text()

    cap = args.cap
    if cap is None and assignee:
        cap = profile_cap(assignee, profiles_dir)
    a = assess(title, body, cap)

    if args.json:
        out = dict(a, board=args.board, task_id=args.task_id, assignee=assignee)
        print(json.dumps(out))
    else:
        print(_format(args.board or "", args.task_id or "", a))

    if args.comment and args.board and args.task_id:
        text = (f"Sizing advisory: est ~{a['required']} turns "
                f"({a['kind']}, files={a['est_files']}, tests={a['est_tests']}) "
                f"vs assignee cap {a['cap']}."
                + (" Consider splitting the card / pre-baking recon."
                   if a["over"] else " Within budget."))
        post_comment(args.board, args.task_id, text, args.hermes_bin)

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
