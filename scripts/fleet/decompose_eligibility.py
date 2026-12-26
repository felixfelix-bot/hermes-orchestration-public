#!/usr/bin/env python3
"""decompose_eligibility.py — free, deterministic pre-gate for auto-decompose.

The gateway auto-decomposer (`gateway/kanban_watchers.py::_auto_decompose_tick`
→ `hermes_cli/kanban_decompose.decompose_task`) calls an **aux LLM** for every
card in the `triage` column, up to `auto_decompose_per_tick` per 60 s dispatcher
tick.  "Does it make sense?" is delegated entirely to the model; there is no
deterministic check before the call, and nothing stops the same card being
re-considered on the next tick.  Result: 3,751 cards created by
`auto-decomposer` (1,687 still open) — a board-flooding, token-burning fan-out.

This module is the **free gate** that should run before any LLM call.  A card is
only worth a decomposer call when it:

  * is actually in `triage`,
  * has not already been specified/decomposed (no spec, no children),
  * carries no explicit `no-decompose` marker,
  * is large enough to describe real work,
  * looks like **multiple** deliverables (fan-out only makes sense then), and
  * (failure-trigger mode) has failed at least `fail_trigger` times.

Pure + stdlib-only so it is cron-safe and unit-testable.  The gateway hook that
consumes `should_decompose()` is a `hermes-agent` follow-up; the guard here uses
`triage_eligibility()` to decide whether the feature is worth enabling at all.
"""
from __future__ import annotations

import glob
import os
import re
import sqlite3
from pathlib import Path

MIN_TITLE_LEN = 12
MIN_BODY_LEN = 80
DEFAULT_FAIL_TRIGGER = 2

NO_DECOMPOSE_RE = re.compile(
    r"(?i)\b(?:no[-_ ]?decompose|do[-_ ]?not[-_ ]?decompose|"
    r"single[-_ ]?task|keep[-_ ]?as[-_ ]?one)\b"
)
_BULLET_RE = re.compile(r"(?m)^\s*(?:[-*+]|\d+[.)])\s+\S")
_AND_RE = re.compile(r"\band\b", re.I)
DECOMPOSE_MARKER_RE = re.compile(r"(?i)(?:^|\s)#decompose\b")
RECON_RE = re.compile(
    r"(?i)\b(recon|read[- ]?only|audit|map|trace|grep|sweep|dossier|"
    r"enumerate|inventory|inspect|forensic|verbatim|survey|probe)\b"
)


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", (text or "").lower()).strip()


def has_no_decompose_marker(title: str, body: str = "") -> bool:
    return bool(NO_DECOMPOSE_RE.search(f"{title or ''} {body or ''}"))


def has_opt_in_marker(title: str, body: str = "") -> bool:
    return bool(DECOMPOSE_MARKER_RE.search(f"{title or ''}\n{body or ''}"))


def is_recon(title: str) -> bool:
    return bool(RECON_RE.search(title or ""))


def looks_multi_deliverable(title: str, body: str = "") -> bool:
    """Cheap heuristic: does the card describe >1 unit of work?"""
    b = body or ""
    if len(_BULLET_RE.findall(b)) >= 2:
        return True
    blob = f"{title or ''} {b}".strip()
    if len(blob) >= MIN_BODY_LEN and _AND_RE.search(b):
        return True
    return False


def should_decompose(
    *,
    title: str,
    body: str = "",
    status: str = "triage",
    has_children: bool = False,
    specified: bool = False,
    created_by: str = "",
    opt_in_only: bool = False,
    opt_in_created_by=(),
    require_multi_deliverable: bool = False,
    consecutive_failures: int = 0,
    fail_trigger: int | None = None,
) -> tuple[bool, str]:
    """Return (eligible, reason).  `eligible` gates a decomposer LLM call.

    Mirrors the gateway's ``hermes_cli.decompose_gate.should_decompose`` so the
    guard's eligible-count and the gateway agree (see the parity test).
    """
    if status != "triage":
        return False, f"not triage (status={status})"
    if has_children or specified:
        return False, "already specified/decomposed"
    if has_no_decompose_marker(title, body):
        return False, "no-decompose marker"
    if opt_in_only:
        allow = {str(c).strip() for c in (opt_in_created_by or ())}
        if not (has_opt_in_marker(title, body)
                or (bool(created_by) and created_by in allow)):
            return False, "not opted in (#decompose or allowlisted creator)"
    if fail_trigger is not None and consecutive_failures < fail_trigger:
        return False, (
            f"failure-trigger not reached "
            f"({consecutive_failures}<{fail_trigger})"
        )
    if len(_norm(title)) < MIN_TITLE_LEN:
        return False, "title too short"
    # The guard only counts cards that look like a fan-out (multi-deliverable);
    # `require_multi_deliverable` is accepted for gateway API parity.
    if not looks_multi_deliverable(title, body):
        return False, "single deliverable (no fan-out shape)"
    return True, "eligible"


def _columns(conn: sqlite3.Connection) -> set[str]:
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def triage_eligibility(boards_dir, *, fail_trigger: int | None = None,
                       opt_in_only: bool = False, opt_in_created_by=(),
                       require_multi_deliverable: bool = False):
    """Scan every board's `triage` column.

    Returns ``(eligible_ids, reason_counts, skipped_ids)`` where
    ``reason_counts`` maps the skip/eligible reason to a count.
    """
    boards_dir = Path(boards_dir)
    eligible: list[str] = []
    skipped: list[str] = []
    reasons: dict[str, int] = {}
    for db in sorted(glob.glob(str(boards_dir / "*/kanban.db"))):
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            cols = _columns(conn)
            if not cols or "status" not in cols:
                continue
            has_links = _has_table(conn, "task_links")
            sel = "id, coalesce(title,''), coalesce(body,'')"
            sel += ", consecutive_failures" if "consecutive_failures" in cols \
                else ", 0"
            sel += ", coalesce(created_by,'')" if "created_by" in cols else ", ''"
            try:
                rows = conn.execute(
                    f"select {sel} from tasks where status='triage'").fetchall()
            except sqlite3.Error:
                continue
            for tid, title, body, fails, created_by in rows:
                has_children = False
                if has_links:
                    try:
                        has_children = conn.execute(
                            "select 1 from task_links where parent_id=? limit 1",
                            (tid,)).fetchone() is not None
                    except sqlite3.Error:
                        pass
                specified = False
                if _has_table(conn, "task_events"):
                    try:
                        specified = conn.execute(
                            "select 1 from task_events where task_id=? and "
                            "kind='specified' limit 1", (tid,)).fetchone() \
                            is not None
                    except sqlite3.Error:
                        pass
                ok, why = should_decompose(
                    title=title, body=body, status="triage",
                    has_children=has_children, specified=specified,
                    created_by=created_by or "",
                    opt_in_only=opt_in_only,
                    opt_in_created_by=opt_in_created_by,
                    require_multi_deliverable=require_multi_deliverable,
                    consecutive_failures=int(fails or 0),
                    fail_trigger=fail_trigger)
                reasons[why] = reasons.get(why, 0) + 1
                (eligible if ok else skipped).append(tid)
        finally:
            conn.close()
    return eligible, reasons, skipped


def _main(argv=None) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--boards-dir", default=os.path.expanduser(
        "~/.hermes/kanban/boards"))
    ap.add_argument("--fail-trigger", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    eligible, reasons, skipped = triage_eligibility(
        args.boards_dir, fail_trigger=args.fail_trigger)
    if args.json:
        print(json.dumps({"eligible": eligible, "reasons": reasons,
                          "skipped": skipped}, indent=1))
    else:
        print(f"[decompose-eligibility] eligible={len(eligible)} "
              f"skipped={len(skipped)}")
        for r, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
            print(f"  {n:5d}  {r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
