#!/usr/bin/env python3
"""card_hygiene_tripwire.py — alert when duplicate/fan-out cards pile up.

The 2026-10 board flood came from two sources (see
`docs/PLAN-card-hygiene-and-decomposer-reform.md`): the gateway auto-decomposer
(3,751 cards created; 1,687 open) and non-idempotent repeat generators
(`fork-pr-steward` re-carded the same PR). This watchdog measures the symptom so
the fix cannot silently regress.

Metrics per scan (over boards_dir/*/kanban.db, open statuses only):

  * ``open``              — cards in a non-terminal status
  * ``dup_title_cards``   — copies beyond the first per (board, normalised title)
  * ``dup_idem_cards``    — copies beyond the first per (board, idempotency_key)
  * ``auto_decomposer``   — open cards with ``created_by='auto-decomposer'``

Prints nothing and exits 0 when healthy (no_agent cron convention: empty
stdout = no message). When the duplicate excess crosses ``--warn-dup`` it prints
one alert line (and, if `operator_alert` is importable, posts it).

Usage:
  card_hygiene_tripwire.py [--boards-dir DIR] [--warn-dup N] [--json]
                           [--out PATH] [--no-write]
"""
from __future__ import annotations

import argparse
import collections
import datetime as _dt
import glob
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_BOARDS = HERMES / "kanban" / "boards"
OPEN = ("triage", "ready", "todo", "scheduled", "blocked", "running", "pending",
        "backlog", "review")
MIN_DUP_TITLE_LEN = 12
DEFAULT_WARN_DUP = 25
# auto-decomposer churn: archived fraction over the terminal set that warrants
# an alert (with a minimum sample so a tiny board can't trip it).
CHURN_WARN = 0.6
CHURN_MIN_SAMPLE = 50


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", (text or "").lower()).strip()


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def evaluate(boards_dir) -> dict:
    """Return the hygiene metrics across every board db under `boards_dir`."""
    boards_dir = Path(boards_dir)
    open_n = dup_title = dup_idem = auto_dec = 0
    ad_done = ad_arch = 0
    boards_touched = 0
    for db in sorted(glob.glob(str(boards_dir / "*/kanban.db"))):
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            if not _has_table(conn, "tasks"):
                continue
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            if "status" not in cols:
                continue
            sel = "coalesce(title,'')"
            sel += ", coalesce(idempotency_key,'')" if "idempotency_key" in cols \
                else ", ''"
            sel += ", coalesce(created_by,'')" if "created_by" in cols else ", ''"
            marks = ",".join("?" for _ in OPEN)
            try:
                rows = conn.execute(
                    f"select {sel} from tasks where status in ({marks})",
                    OPEN).fetchall()
            except sqlite3.Error:
                continue
            boards_touched += 1
            seen_title: collections.Counter = collections.Counter()
            seen_idem: collections.Counter = collections.Counter()
            for title, idem, created_by in rows:
                open_n += 1
                if created_by == "auto-decomposer":
                    auto_dec += 1
                nkey = _norm(title)
                if len(nkey) >= MIN_DUP_TITLE_LEN:
                    seen_title[nkey] += 1
                if idem:
                    seen_idem[idem] += 1
            dup_title += sum(n - 1 for n in seen_title.values() if n > 1)
            dup_idem += sum(n - 1 for n in seen_idem.values() if n > 1)
            # auto-decomposer outcome churn (all-time done vs archived).
            if "created_by" in cols:
                try:
                    for st, n in conn.execute(
                        "select status, count(*) from tasks where "
                        "created_by='auto-decomposer' and status in "
                        "('done','archived') group by status"):
                        if st == "done":
                            ad_done += n
                        elif st == "archived":
                            ad_arch += n
                except sqlite3.Error:
                    pass
        finally:
            conn.close()
    ad_total = ad_done + ad_arch
    return {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                timespec="seconds"),
            "boards": boards_touched, "open": open_n,
            "dup_title_cards": dup_title, "dup_idem_cards": dup_idem,
            "duplicate_excess": dup_title + dup_idem,
            "auto_decomposer": auto_dec,
            "auto_decomposer_done": ad_done,
            "auto_decomposer_archived": ad_arch,
            "auto_decomposer_churn": (round(ad_arch / ad_total, 2)
                                      if ad_total else None)}


def _alert(metrics: dict, warn: int) -> str | None:
    parts = []
    excess = metrics["duplicate_excess"]
    if excess >= warn:
        parts.append(
            f"{excess} duplicate card(s) across {metrics['boards']} boards "
            f"exceed warn={warn} (dup_title={metrics['dup_title_cards']}, "
            f"dup_idem={metrics['dup_idem_cards']}, "
            f"auto_decomposer_open={metrics['auto_decomposer']})")
    churn = metrics.get("auto_decomposer_churn")
    ad_terminal = (metrics.get("auto_decomposer_done", 0)
                   + metrics.get("auto_decomposer_archived", 0))
    if churn is not None and churn > CHURN_WARN and ad_terminal >= CHURN_MIN_SAMPLE:
        parts.append(
            f"auto-decomposer churn {churn:.0%} archived "
            f"(done={metrics['auto_decomposer_done']}, "
            f"archived={metrics['auto_decomposer_archived']})")
    if not parts:
        return None
    return ("card-hygiene: " + "; ".join(parts)
            + ". Run: ready_task_classify.py --apply-supersede (report first).")


def _post(msg: str) -> None:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from operator_alert import post_alert  # type: ignore
        post_alert(msg, topic="card-hygiene", cooldown_s=3600)
    except Exception:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--boards-dir", default=str(DEFAULT_BOARDS))
    ap.add_argument("--warn-dup", type=int, default=DEFAULT_WARN_DUP)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)
    metrics = evaluate(args.boards_dir)
    msg = _alert(metrics, args.warn_dup)
    if args.json:
        print(json.dumps({"metrics": metrics, "alert": msg}, indent=1))
    elif msg:
        print(msg)
    if msg:
        _post(msg)
    if not args.no_write:
        out = Path(args.out) if args.out else (
            HERMES / "logs" / "card-hygiene.json")
        try:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(metrics, indent=1))
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
