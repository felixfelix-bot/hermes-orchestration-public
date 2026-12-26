#!/usr/bin/env python3
"""operator_gated_audit.py — audit the 555 `operator_gated` blocked cards.

That bucket conflates three things:
  * genuine unmet-parent gating (a linked parent is still open);
  * **stale dependency blocks** — every linked parent is now `done`/`archived`
    but the child stayed `blocked` (the `parents_not_done` freeze in
    `completed-but-blocked-writeback.md`, where a stuck parent holds children);
  * operator holds (`needs_input` / `capability`).

READ-ONLY by default: classify + count, so we act only on a proven stale class.
`--apply` releases the stale-dependency subset via the CLI `unblock` (the correct
transition + event, so `recompute_ready` promotes it once parents are terminal).
Never touches `fleet-offload:` handshakes or `needs_input`/`capability` holds.

Usage:
  operator_gated_audit.py [--board B ...] [--sample N] [--apply] [--artifact P] [--json]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "governance"))
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

REPO = HERE.parents[1]
RE_TID = re.compile(r"t_[0-9a-fA-F]+")
TERMINAL = ("done", "archived")
HOLD_REASONS = ("needs_input", "capability")
DEFAULT_MAX = 400


def _boards(slugs):
    if slugs:
        return [ge.BOARDS / s for s in slugs]
    return sorted(p.parent for p in ge.BOARDS.glob("*/kanban.db"))


def _has_table(conn, name):
    try:
        return conn.execute("select 1 from sqlite_master where type='table' and name=?",
                            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _cols(conn):
    try:
        return {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    except sqlite3.Error:
        return set()


def _reason(conn, tid):
    parts = []
    if _has_table(conn, "task_events"):
        try:
            r = conn.execute("select coalesce(payload,'') from task_events where "
                             "task_id=? and kind='blocked' order by id desc limit 1",
                             (tid,)).fetchone()
            if r:
                parts.append(r[0] or "")
        except sqlite3.Error:
            pass
    if _has_table(conn, "task_comments"):
        try:
            r = conn.execute("select coalesce(body,'') from task_comments where "
                             "task_id=? order by created_at desc limit 1",
                             (tid,)).fetchone()
            if r:
                parts.append(r[0] or "")
        except sqlite3.Error:
            pass
    return "\n".join(parts)


def _parents(conn, tid):
    if not _has_table(conn, "task_events"):
        return []
    ids = []
    try:
        for (payload,) in conn.execute(
                "select coalesce(payload,'') from task_events where task_id=? "
                "and kind='linked'", (tid,)):
            try:
                d = json.loads(payload or "{}")
                if isinstance(d, dict):
                    for k in ("parent", "parent_id", "id", "other"):
                        v = d.get(k)
                        if isinstance(v, str) and v.startswith("t_"):
                            ids.append(v)
            except (ValueError, TypeError):
                ids.extend(RE_TID.findall(payload or ""))
    except sqlite3.Error:
        return []
    return list(dict.fromkeys(ids))


def _status(conn, tid):
    try:
        r = conn.execute("select status from tasks where id=?", (tid,)).fetchone()
        return r[0] if r else None
    except sqlite3.Error:
        return None


def _klass(reason, parent_statuses, block_kind=""):
    low = reason.lower()
    bk = str(block_kind or "").lower()
    if "fleet-offload:" in low:
        return "fleet_offload_handshake"
    if bk in HOLD_REASONS or any(h in low for h in HOLD_REASONS):
        return "operator_hold"
    if parent_statuses:
        if all(s in TERMINAL for s in parent_statuses):
            return "stale_dependency"
        return "open_dependency"
    if "parents_not_done" in low:
        # reason says a parent blocks it, but no linked edge was recorded.
        return "dependency_no_edge"
    return "unknown"


def audit(slugs, sample=0, now=None):
    rows = []
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            cols = _cols(conn)
            if not cols:
                continue
            have_bk = "block_kind" in cols
            have_ca = "completed_at" in cols
            where = "status='blocked'"
            if have_bk:
                where += " and coalesce(block_kind,'')!='completion'"
            if have_ca:
                where += " and completed_at is null"
            sel = ("id" + (", worker_pid" if "worker_pid" in cols else ", NULL")
                   + (", coalesce(block_kind,'')" if have_bk else ", ''"))
            try:
                tasks = conn.execute(f"select {sel} from tasks where {where}").fetchall()
            except sqlite3.Error:
                continue
            for tid, worker_pid, block_kind in tasks:
                reason = _reason(conn, tid)
                if "fleet-offload:" in reason.lower():
                    continue
                parents = _parents(conn, tid)
                pstat = [s for s in (_status(conn, p) for p in parents) if s]
                k = _klass(reason, pstat, block_kind)
                rows.append({"board": bdir.name, "id": tid, "klass": k,
                             "worker_pid": worker_pid, "block_kind": block_kind,
                             "parents": parents, "parent_status": pstat,
                             "reason": reason.strip()[:160]})
        finally:
            conn.close()
    summary = {}
    for r in rows:
        summary[r["klass"]] = summary.get(r["klass"], 0) + 1
    shown = rows[:sample] if sample else rows
    return {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                timespec="seconds"),
            "total": len(rows), "summary": summary, "rows": shown}


def _unblock(board, tid):
    try:
        r = subprocess.run([os.environ.get("HERMES_BIN") or "hermes", "kanban",
                            "--board", board, "unblock", tid],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0, (r.stdout + r.stderr).strip()[:160]
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:160]


def release_stale(result, apply=False, unblock_fn=None):
    unblock_fn = unblock_fn or _unblock
    released = []
    for r in result["rows"]:
        if r["klass"] != "stale_dependency" or r.get("worker_pid"):
            continue
        if not apply:
            released.append(dict(r, applied=False))
            continue
        ok, msg = unblock_fn(r["board"], r["id"])
        released.append(dict(r, applied=ok, result=msg))
    return released


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--sample", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--artifact")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = audit(args.boards, sample=args.sample)
    applied = release_stale(res, apply=args.apply)
    res["stale_released" if args.apply else "stale_releasable"] = len(
        [r for r in applied if args.apply and r.get("applied")]
        if args.apply else applied)
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        print(f"[operator-audit] total={res['total']} {res['summary']}")
        for k, n in res["summary"].items():
            if k == "stale_dependency" and n:
                print(f"  stale_dependency={n} -> "
                      f"{'released' if args.apply else 'releasable (--apply)'}")
    art = (Path(args.artifact) if args.artifact else
           REPO / "state" / "reports" /
           f"operator-gated-audit-{_dt.date.today().isoformat()}.json")
    try:
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_text(json.dumps(res, indent=1))
        print(f"[operator-audit] wrote {art}")
    except OSError as e:
        print(f"[operator-audit] artifact write skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
