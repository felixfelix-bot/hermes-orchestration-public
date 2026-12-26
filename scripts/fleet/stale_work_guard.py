#!/usr/bin/env python3
"""stale_work_guard.py — move stale cards to a reversible operator queue.

Project lifecycle is the top gate. A project is declared in
``state/fleet/projects.json``; every board in that project inherits its status.

A card is **stale** when:

  * its project is paused/archived; or
  * the source is closed/merged (when a source is recorded); or
  * the source has had no *external* activity for longer than the TTL; or
  * the card is past its hard cap (generated cards only).

Stale cards are moved to ``status=blocked`` + ``block_kind=stale``. They are
never deleted. The dispatcher never spawns them and the lifecycle governor never
revives them. An operator can approve (back to ready) or archive.

Usage:
  stale_work_guard.py list [--project market] [--json]
  stale_work_guard.py backfill --project market [--apply]
  stale_work_guard.py check --board market --task t_123 [--json]
  stale_work_guard.py approve --board market --task t_123 [--ttl 7d]
  stale_work_guard.py archive --board market --task t_123
  stale_work_guard.py report
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("STALE_GUARD_HERMES", os.path.expanduser("~/.hermes")))
BOARDS = Path(os.environ.get("STALE_GUARD_BOARDS", HERMES / "kanban" / "boards"))
_REPO_PROJECTS = Path(__file__).resolve().parent.parent.parent / "state" / "fleet" / "projects.json"
PROJECTS = Path(os.environ.get("STALE_GUARD_PROJECTS", _REPO_PROJECTS))
if not PROJECTS.exists():
    # Installed copy lives at <hermes>/scripts; the repo-relative path above is
    # then wrong. Fall back to the deployed registry.
    PROJECTS = HERMES / "bot" / "projects.json"
LOG = Path(os.environ.get("STALE_GUARD_LOG", HERMES / "bot" / "stale_work.jsonl"))
try:
    import stale_provenance as _prov
except Exception:  # pragma: no cover - deploy-order safety
    _prov = None

TERMINAL = ("done", "archived", "completed")
NON_TERMINAL = ("ready", "todo", "triage", "running", "scheduled", "review", "backlog", "blocked")
STALE_KIND = "stale"
# Hard TTLs apply to generated cards only. Manual cards created by `user`
# have no TTL; blocking them on age would hide real operator work.
GENERATED_CREATORS = {
    "auto-decomposer", "github-sync", "github-kanban-sync",
    "gh-kanban-sync", "fork-pr-steward", "review-detector",
    "plebeian-review-detector", "review-loop",
}


def load_projects() -> dict:
    try:
        data = json.loads(PROJECTS.read_text())
    except Exception:
        return {"defaults": {}, "projects": {}}
    if not isinstance(data, dict):
        return {"defaults": {}, "projects": {}}
    data.setdefault("defaults", {})
    data.setdefault("projects", {})
    return data


def project_for_board(board: str, projects: dict | None = None) -> tuple[str, dict]:
    """Return (project_name, project_cfg) for a board, or ('', {}) if unowned."""
    projects = projects or load_projects()
    for name, cfg in (projects.get("projects") or {}).items():
        if board in (cfg.get("boards") or []):
            return name, cfg
    try:
        bj = json.loads((BOARDS / board / "board.json").read_text())
        pid = bj.get("project_id")
        if pid and pid in (projects.get("projects") or {}):
            return pid, projects["projects"][pid]
    except Exception:
        pass
    return "", {}


def _merge_provenance(board: str, task: dict) -> dict:
    """Attach the sidecar source record to a task row (non-destructive)."""
    if _prov is not None and task.get("id"):
        try:
            rec = _prov.get(board, str(task["id"]))
        except Exception:
            rec = {}
        if rec:
            for k in ("source", "source_state", "source_type",
                      "source_last_external_activity", "note"):
                if k in rec and k not in task:
                    task[k] = rec[k]
            if "approved_until" in rec and "approved_until" not in task:
                task["approved_until"] = rec["approved_until"]
    return task


def _task_row(conn: sqlite3.Connection, tid: str, board: str = "") -> dict | None:
    conn.row_factory = sqlite3.Row
    r = conn.execute(
        "SELECT id,title,status,block_kind,created_at,started_at,worker_pid,"
        "last_failure_error,consecutive_failures,created_by,idempotency_key "
        "FROM tasks WHERE id=?", (tid,)
    ).fetchone()
    if not r:
        return None
    task = dict(r)
    return _merge_provenance(board, task) if board else task


def task_gate(board: str, task_id: str, projects: dict | None = None,
              allowed_statuses: tuple[str, ...] = ("ready",)) -> tuple[bool, str]:
    """Dispatch/PR gate for one card.

    The project status is the top gate. A card must be in an allowed status,
    must not be parked in the stale queue, and must not be stale by source/TTL.
    Returns (allowed, reason). Fail-closed on a missing DB only when the board
    itself is known; an unknown board/project is allowed for operator work.
    """
    projects = projects or load_projects()
    name, cfg = project_for_board(board, projects)
    if cfg:
        status = str(cfg.get("status") or "active").lower()
        if status in ("paused", "archived"):
            return False, f"project_{status}:{name}"
    db = BOARDS / board / "kanban.db"
    if not db.exists():
        return False, "board_db_missing"
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        task = _task_row(conn, task_id, board)
    finally:
        conn.close()
    if not task:
        return False, "task_missing"
    status = str(task.get("status") or "").lower()
    if allowed_statuses and status not in allowed_statuses:
        return False, f"status_{status or 'unknown'}"
    if str(task.get("block_kind") or "").lower() == STALE_KIND:
        return False, "stale_queue"
    reason = stale_reason(board, task, projects)
    if reason:
        return False, reason
    return True, "ok"


def stale_reason(board: str, task: dict, projects: dict | None = None,
                 now: float | None = None) -> str | None:
    """Pure-ish staleness decision. Empty/None means the card may run."""
    projects = projects or load_projects()
    defaults = projects.get("defaults") or {}
    now = time.time() if now is None else now
    name, cfg = project_for_board(board, projects)
    if cfg:
        status = str(cfg.get("status") or "active").lower()
        if status in ("paused", "archived"):
            return f"project_{status}:{name}"
    # Operator approval is a time-boxed override; it never overrides the
    # project gate above.
    try:
        approved_until = float(task.get("approved_until") or 0)
    except (TypeError, ValueError):
        approved_until = 0.0
    if approved_until and now < approved_until:
        return None
    # Optional source provenance, if a producer has recorded it.
    src_state = str(task.get("source_state") or "").lower()
    if src_state in ("closed", "merged"):
        return "source_terminal"
    src_ts = task.get("source_last_external_activity")
    ttl_days = float((cfg or {}).get("ttl_days") or defaults.get("review_ttl_days", 7))
    if src_ts:
        try:
            age_days = (now - float(src_ts)) / 86400.0
            if age_days > ttl_days:
                return f"source_stale:{age_days:.1f}d>{ttl_days:.0f}d"
        except (TypeError, ValueError):
            pass
    # Hard cap for GENERATED cards with no provenance. Manual cards have no
    # TTL: an old unstarted operator card is not stale merely because of age.
    created_by = str(task.get("created_by") or "").strip().lower()
    generated = bool(task.get("source") or task.get("source_type")
                     or created_by in GENERATED_CREATORS)
    hard_cap = float((cfg or {}).get("hard_cap_days") or defaults.get("hard_cap_days", 14))
    if not src_ts and generated:
        try:
            age_days = (now - float(task.get("created_at") or now)) / 86400.0
            if age_days > hard_cap:
                return f"card_expired:{age_days:.1f}d>{hard_cap:.0f}d"
        except (TypeError, ValueError):
            pass
    return None


def _log(rec: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _mark_stale(conn: sqlite3.Connection, board: str, task: dict, reason: str,
                apply: bool = True) -> bool:
    tid = task["id"]
    if task.get("worker_pid"):
        try:
            os.kill(int(task["worker_pid"]), 0)
            print(f"SKIP {board}/{tid}: live worker pid {task['worker_pid']}",
                  file=sys.stderr)
            return False
        except (OSError, ValueError):
            pass
    if not apply:
        return True
    conn.execute(
        "UPDATE tasks SET status='blocked', block_kind=?, last_failure_error=?, "
        "consecutive_failures=0, worker_pid=NULL, claim_lock=NULL, "
        "claim_expires=NULL, last_heartbeat_at=NULL WHERE id=?",
        (STALE_KIND, f"stale: {reason}", tid),
    )
    conn.execute(
        "INSERT INTO task_events(task_id,run_id,kind,payload,created_at) "
        "VALUES(?,NULL,'blocked',?,strftime('%Y-%m-%d %H:%M:%S','now'))",
        (tid, json.dumps({"kind": STALE_KIND, "reason": reason}, sort_keys=True)),
    )
    conn.commit()
    _log({"ts": time.time(), "board": board, "task": tid, "action": "stale",
          "reason": reason})
    return True


def cmd_backfill(args) -> int:
    projects = load_projects()
    name = args.project
    cfg = (projects.get("projects") or {}).get(name)
    if not cfg:
        print(f"unknown project {name}", file=sys.stderr)
        return 2
    total = moved = skipped = 0
    for board in cfg.get("boards") or []:
        db = BOARDS / board / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            conn.row_factory = sqlite3.Row
            q = ("SELECT id,title,status,block_kind,created_at,started_at,worker_pid,"
                 "last_failure_error,consecutive_failures,created_by,idempotency_key "
                 "FROM tasks WHERE status IN (%s)" % ",".join("?" * len(NON_TERMINAL)))
            rows = [dict(r) for r in conn.execute(q, NON_TERMINAL)]
            for task in rows:
                task = _merge_provenance(board, task)
                total += 1
                if task.get("block_kind") == STALE_KIND:
                    continue
                reason = stale_reason(board, task, projects)
                if not reason:
                    continue
                if _mark_stale(conn, board, task, reason, apply=args.apply):
                    moved += 1
                else:
                    skipped += 1
        finally:
            conn.close()
    verb = "moved" if args.apply else "would move"
    print(f"{verb} {moved}/{total} cards to stale for {name}; skipped_live={skipped}")
    return 0


def cmd_list(args) -> int:
    projects = load_projects()
    out = []
    names = [args.project] if args.project else list((projects.get("projects") or {}))
    for name in names:
        cfg = (projects.get("projects") or {}).get(name) or {}
        for board in cfg.get("boards") or []:
            db = BOARDS / board / "kanban.db"
            if not db.exists():
                continue
            conn = sqlite3.connect(str(db))
            try:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT id,title,status,block_kind,created_at,created_by,"
                    "idempotency_key FROM tasks "
                    "WHERE status NOT IN (?,?,?) ORDER BY created_at", TERMINAL
                ).fetchall()
                for r in rows:
                    d = _merge_provenance(board, dict(r))
                    d.update({"project": name, "board": board,
                              "stale": stale_reason(board, d, projects)})
                    out.append(d)
            finally:
                conn.close()
    if args.json:
        print(json.dumps(out, indent=1))
        return 0
    for d in out:
        print(f"{d['board']:28} {d['id']:12} {d['status']:9} "
              f"stale={d['stale'] or '-':24} {d['title'][:70]}")
    print(f"total={len(out)} stale={sum(1 for d in out if d['stale'])}")
    return 0


def cmd_check(args) -> int:
    projects = load_projects()
    db = BOARDS / args.board / "kanban.db"
    if not db.exists():
        print(f"no board {args.board}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(str(db))
    try:
        task = _task_row(conn, args.task, args.board)
    finally:
        conn.close()
    if not task:
        print(f"no task {args.task}", file=sys.stderr)
        return 2
    reason = stale_reason(args.board, task, projects)
    if args.json:
        print(json.dumps({"board": args.board, "task": args.task,
                          "stale": bool(reason), "reason": reason}, indent=1))
    elif reason:
        print(f"STALE {args.board}/{args.task}: {reason}")
    return 1 if reason else 0


def _set_status(board: str, tid: str, status: str, block_kind, error, event: str) -> int:
    db = BOARDS / board / "kanban.db"
    if not db.exists():
        print(f"no board {board}", file=sys.stderr)
        return 2
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE tasks SET status=?, block_kind=?, last_failure_error=?, "
            "consecutive_failures=0 WHERE id=?", (status, block_kind, error, tid))
        conn.execute(
            "INSERT INTO task_events(task_id,run_id,kind,payload,created_at) "
            "VALUES(?,NULL,?,?,strftime('%Y-%m-%d %H:%M:%S','now'))",
            (tid, event, json.dumps({"by": "stale_work_guard"}, sort_keys=True)))
        conn.commit()
    finally:
        conn.close()
    return 0


def _ttl_seconds(text: str) -> float:
    """Parse operator TTLs: 7d, 12h, 30m, or a plain number of seconds."""
    raw = str(text or "").strip().lower()
    if not raw:
        return 7 * 86400.0
    unit = raw[-1]
    try:
        value = float(raw[:-1] if unit in "dhms" else raw)
    except ValueError:
        return 7 * 86400.0
    return value * {"d": 86400, "h": 3600, "m": 60, "s": 1}.get(unit, 1)


def cmd_approve(args) -> int:
    until = time.time() + _ttl_seconds(args.ttl)
    if _prov is not None:
        try:
            _prov.record(args.board, args.task, approved_until=until,
                         note=f"operator approved until {int(until)}")
        except Exception as exc:
            print(f"approve: provenance write failed: {exc}", file=sys.stderr)
            return 1
    rc = _set_status(args.board, args.task, "ready", None, None, "unblocked")
    _log({"ts": time.time(), "board": args.board, "task": args.task,
          "action": "approve", "ttl": args.ttl, "approved_until": until})
    print(f"approved {args.board}/{args.task} (ttl {args.ttl}) — project status "
          f"still gates it; unarchive the project to dispatch")
    return rc


def cmd_archive(args) -> int:
    rc = _set_status(args.board, args.task, "archived", None, None, "archived")
    _log({"ts": time.time(), "board": args.board, "task": args.task,
          "action": "archive"})
    print(f"archived {args.board}/{args.task}")
    return rc


def cmd_report(args) -> int:
    """Report stale candidates without changing any card.

    ``--all-boards`` scans every board with a DB; ``--active-only`` skips
    boards in paused/archived projects and archived boards. This is the
    report-mode used by the daily operator report.
    """
    projects = load_projects()
    rows = []
    already_stale = 0
    for bdir in sorted(BOARDS.iterdir()):
        if not bdir.is_dir() or bdir.name.startswith(("_", ".")):
            continue
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        board = bdir.name
        try:
            bj = json.loads((bdir / "board.json").read_text())
        except Exception:
            bj = {}
        name, cfg = project_for_board(board, projects)
        if getattr(args, "active_only", False):
            if bj.get("archived"):
                continue
            if cfg and str(cfg.get("status") or "active").lower() in (
                    "paused", "archived"):
                continue
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            q = ("SELECT id,title,status,block_kind,created_at,created_by,"
                 "idempotency_key FROM tasks "
                 "WHERE status NOT IN (?,?,?) ORDER BY created_at")
            for r in conn.execute(q, TERMINAL):
                d = _merge_provenance(board, dict(r))
                if str(d.get("block_kind") or "").lower() == STALE_KIND:
                    already_stale += 1
                    continue
                reason = stale_reason(board, d, projects)
                d.update({"project": name, "board": board,
                          "stale": reason or ""})
                if reason:
                    rows.append(d)
        finally:
            conn.close()
    payload = {"generated_at": time.time(), "count": len(rows),
               "already_stale": already_stale, "rows": rows}
    if getattr(args, "write", ""):
        out = Path(os.path.expanduser(args.write))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=1) + "\n")
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=1))
    else:
        for d in rows:
            print(f"{d['board']:28} {d['id']:12} {d['status']:9} "
                  f"stale={d['stale']:28} {d['title'][:60]}")
        print(f"stale_candidates={len(rows)} already_stale={already_stale}")
    return 0


def cmd_gate(args) -> int:
    allowed, reason = task_gate(args.board, args.task)
    if args.json:
        print(json.dumps({"board": args.board, "task": args.task,
                          "allowed": allowed, "reason": reason}, indent=1))
    elif not allowed:
        print(f"BLOCKED {args.board}/{args.task}: {reason}")
    return 0 if allowed else 1


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backfill")
    b.add_argument("--project", required=True)
    b.add_argument("--apply", action="store_true")
    b.set_defaults(fn=cmd_backfill)

    l = sub.add_parser("list")
    l.add_argument("--project", default="")
    l.add_argument("--json", action="store_true")
    l.set_defaults(fn=cmd_list)

    c = sub.add_parser("check")
    c.add_argument("--board", required=True)
    c.add_argument("--task", required=True)
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_check)

    a = sub.add_parser("approve")
    a.add_argument("--board", required=True)
    a.add_argument("--task", required=True)
    a.add_argument("--ttl", default="7d")
    a.set_defaults(fn=cmd_approve)

    x = sub.add_parser("archive")
    x.add_argument("--board", required=True)
    x.add_argument("--task", required=True)
    x.set_defaults(fn=cmd_archive)

    r = sub.add_parser("report")
    r.add_argument("--all-boards", action="store_true", default=True)
    r.add_argument("--active-only", action="store_true")
    r.add_argument("--json", action="store_true")
    r.add_argument("--write", default="")
    r.set_defaults(fn=cmd_report)

    g = sub.add_parser("gate")
    g.add_argument("--board", required=True)
    g.add_argument("--task", required=True)
    g.add_argument("--json", action="store_true")
    g.set_defaults(fn=cmd_gate)

    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
