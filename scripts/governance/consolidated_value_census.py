#!/usr/bin/env python3
"""Blast-radius census for the `consolidated` gate hardening (t_d94839f1).

`consolidated` is the fleet's "done == landed" gate. Until this card it was
credited by ONE loose pattern matched anywhere in a card's evidence blob
(result + last 30 comments), with no requirement that the value be concrete and
no notion of an *illustrative* context — so a card that documented the shape of
the evidence line it intended to produce credited the gate
(hermes-for-friends:t_4112c589 comment 169 quoted `…/pull/<N>` as an example of
what option (C) would emit; the next `gate_engine.py evaluate` passed
`consolidated` for that card).

This script answers the card's open question — *which* live cards were credited
by prose rather than a real merge — by re-checking every card on every board
with the hardened engine and the frozen loose pattern side by side:

  credited_loose   the pre-t_d94839f1 pattern matched
  credited_strict  `gate_engine.consolidated_present()` (hardened) is True
  flip             credited_loose and not credited_strict  -> needs a human eye

It is READ-ONLY (SQLite opened with mode=ro; no board state is touched) and
idempotent. Run it after any change to RE_CONSOLIDATED / consolidated_present():

  python3 scripts/governance/consolidated_value_census.py --json ~/reports/c.json

Every flip is printed with the offending line and the rule that rejected it, so
the reviewer can confirm a flip is a documented shape and not real evidence.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_engine as ge  # type: ignore  # noqa: E402

BOARD_ROOT = Path(os.path.expanduser("~/.hermes/kanban/boards"))

# Frozen copy of the pattern replaced by t_d94839f1 — the "before" side of the
# census. Do NOT widen it; it exists to measure what the loose rule credited.
LOOSE_RE = re.compile(
    r"consolidated\s*[:=]\s*(?:merged?\s+[0-9a-f]{7,40}|pr\s+https?://\S+)", re.I)


def boards() -> list[Path]:
    out = [p for p in sorted(BOARD_ROOT.glob("*/kanban.db"))]
    d = Path(os.path.expanduser("~/.hermes/kanban.db"))
    if d.is_file():
        out.append(d)
    return out


def _reject_reason(value: str, line: str, ctx: list[str]) -> str:
    """Why the hardened rule refuses `value` (for the reviewer, not for logic)."""
    if ge.RE_CONSOLIDATED_PLACEHOLDER.search(value):
        return "placeholder-value"
    if ge.RE_CONSOLIDATED_FAKE_HOST.search(value):
        return "fake-host"
    if any(ge.RE_CONSOLIDATED_ILLUSTRATIVE.search(c) for c in [line] + ctx):
        return "illustrative-context"
    return "no-concrete-value"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after N boards (debugging)")
    a = ap.parse_args(argv)

    gates = ge.load_gates()
    n_boards = n_tasks = loose = strict = 0
    flips: list[dict] = []
    for db in boards():
        if a.limit and n_boards >= a.limit:
            break
        board = db.parent.name if db.name == "kanban.db" else "default"
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error:
            continue
        try:
            n_boards += 1
            try:
                rows = list(conn.execute(
                    "select id, title, result from tasks"))
            except sqlite3.Error:
                continue
            for tid, title, result in rows:
                n_tasks += 1
                text = ge.evidence_text(conn, tid, result)
                if not text or not LOOSE_RE.search(text):
                    continue
                loose += 1
                if ge.consolidated_present(text):
                    strict += 1
                    continue
                lines = text.splitlines()
                skip = re.compile(r"^\s*$")
                details = []
                for i, line in enumerate(lines):
                    for m in LOOSE_RE.finditer(line):
                        ctx = []
                        for step in (-1, 1):
                            j = i + step
                            while 0 <= j < len(lines) and (skip.match(lines[j])
                                                           or ge.RE_FENCE.match(lines[j])):
                                j += step
                            if 0 <= j < len(lines):
                                ctx.append(lines[j])
                        details.append({
                            "line": line.strip()[:220],
                            "reason": _reject_reason(m.group(0), line, ctx),
                            "neighbours": [c.strip()[:160] for c in ctx],
                        })
                # tier, for triage: only code-tier cards can be blocked by this
                try:
                    tags = ge.board_tags(conn, tid, gates)
                except Exception:
                    tags = []
                flips.append({"board": board, "id": tid, "title": (title or "")[:90],
                              "tier": ge.classify_tier(board, tags, gates),
                              "matches": details[:4]})
        finally:
            conn.close()

    summary = {"boards_scanned": n_boards, "tasks_scanned": n_tasks,
               "cards_credited_loose": loose, "cards_credited_strict": strict,
               "cards_flipping": len(flips), "engine": ge.__file__}
    print(json.dumps(summary, indent=1))
    if flips:
        print("--- flips (loose PASS -> hardened MISSING) ---")
        for f in flips:
            print(f"{f['board']}/{f['id']} [{f['tier']}] {f['title']}")
            for d in f["matches"]:
                print(f"    {d['reason']:<22} {d['line']}")
    if a.json:
        Path(os.path.expanduser(a.json)).write_text(
            json.dumps({"summary": summary, "flips": flips}, indent=1))
        print(f"wrote {a.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
