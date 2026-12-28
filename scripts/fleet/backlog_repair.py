#!/usr/bin/env python3
"""backlog_repair.py — apply the deterministic Tier-2/3 backlog repairs.

Consumes the read-only `backlog_triage.py` report and builds reversible
actions:

  stale_home          rewrite /home/fleet -> /home/fleet, or fall back
                      to the repo root / a scratch workspace
  missing_profile     generic assignees (default/operator/user/...) ->
                      worker-base; specialised profiles stay for review
  missing_workspace   ready cards only: repo root if it exists, else scratch
  tracking            archive only explicit TRACKING/PARKED/SUPERSEDED/
                      OBSOLETE/DUPLICATE titles with no active relative
  stale_ready         archive only >90d old AND >45d idle, on boards that are
                      not dispatch-enabled, with no active relative
  parents_done        unblock blocked cards whose parents are done, unless the
                      block kind is needs_input

Dry-run by default. `--apply` backs up every touched board DB, writes an audit
line per action, and never deletes rows (archive is soft; SQL updates keep the
old value in the audit record).

Usage:
  backlog_repair.py [--report PATH] [--apply] [--bucket B,C] [--limit N] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN = HERMES / "kanban" / "boards"
REPORT = BOT / "backlog_triage_report.json"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
AUDIT = BOT / "backlog_repair_audit.jsonl"
BACKUPS = BOT / "backups"
POLICY_FILE = BOT / "backlog_repair.yaml"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))

OLD_HOME = "/home/fleet"
NEW_HOME = "/home/fleet"
GENERIC_OWNERS = {"default", "operator", "user", "root", "fleet",
                  "fleet"}
PROFILE_MAP = {
    "reviewer": "worker-reviewer-kimi-code",
    "worker-reviewer-qwen": "worker-reviewer-kimi-code",
    "worker-orchestration": "worker-base",
}
DEAD_TITLE = re.compile(r"^\s*(TRACKING|PARKED|SUPERSEDED|OBSOLETE|DUPLICATE)\b",
                        re.IGNORECASE)
LIVE_TITLE = re.compile(r"(TRACKING|DECISION|HUMAN TAP|needs.?input|blocked|"
                        r"gated|do not dispatch|operator gate|awaiting|"
                        r"approval)", re.IGNORECASE)
DEFAULTS = {
    "stale_ready_days": 90,
    "stale_idle_days": 45,
    "max_parents_promote": 40,
    "archive_stale_boards": {},
}


def load_policy(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    try:
        import yaml
        data = yaml.safe_load(Path(path or POLICY_FILE).read_text()) or {}
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    return cfg


def _read(path: Path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _write(path: Path, value) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True))
    tmp.replace(p)


def _profiles() -> set[str]:
    try:
        return {p.name for p in (HERMES / "profiles").iterdir() if p.is_dir()}
    except Exception:
        return set()


def _dispatch_boards() -> set[str]:
    try:
        return set((_read(POLICY, {}) or {}).get("boards") or [])
    except Exception:
        return set()


def _board_db(board: str, board_root: Path | None = None) -> Path:
    return Path(board_root or KANBAN) / board / "kanban.db"


def _active_relative(db: Path, task_id: str) -> bool:
    """True when a ready/running/blocked parent or child is linked."""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT parent_id, child_id FROM task_links "
            "WHERE parent_id=? OR child_id=?", (task_id, task_id)).fetchall()
        ids = {r["parent_id"] for r in rows} | {r["child_id"] for r in rows}
        ids.discard(task_id)
        if not ids:
            con.close()
            return False
        q = ("SELECT COUNT(*) FROM tasks WHERE id IN (%s) "
             "AND status IN ('ready','running','blocked')" % ",".join("?" * len(ids)))
        n = con.execute(q, tuple(ids)).fetchone()[0]
        con.close()
        return n > 0
    except Exception:
        return True  # fail closed: do not archive on an unknown graph


def _repo_root(path: str) -> str:
    if "/.worktrees/" in path:
        return path.split("/.worktrees/")[0].rstrip("/")
    return ""


def _build_workspace(path: str, exists) -> tuple[str | None, str]:
    """Return (new_workspace, kind) for a stale/missing path."""
    p = (path or "").replace(OLD_HOME, NEW_HOME)
    if p and exists(p):
        return p, "existing"
    root = _repo_root(p)
    if root and exists(root):
        return root, "repo-root"
    if p.startswith(f"{NEW_HOME}/repos/"):
        cand = "/".join(p.split("/")[:5])  # <home>/repos/<repo>
        if exists(cand):
            return cand, "repo-root"
    return None, "scratch"


def build_actions(report: dict, *, profiles: set[str] | None = None,
                  dispatch: set[str] | None = None,
                  exists=None, now: float | None = None,
                  board_root: Path | None = None,
                  cfg: dict | None = None) -> list[dict]:
    cfg = {**DEFAULTS, **(cfg or {})}
    profiles = profiles if profiles is not None else _profiles()
    dispatch = dispatch if dispatch is not None else _dispatch_boards()
    exists = exists or os.path.exists
    now = now or time.time()
    root = Path(board_root or KANBAN)
    actions = []

    stale_home_keys = {(i.get("board"), i.get("task_id"))
                       for i in (report.get("repairs") or [])
                       if i.get("bucket") == "stale_home"}
    seen = set()
    for item in report.get("repairs") or []:
        board, tid = item.get("board"), item.get("task_id")
        bucket = item.get("bucket")
        db = _board_db(board, root)
        if (board, tid, bucket) in seen:
            continue
        seen.add((board, tid, bucket))
        status = task_field(db, tid, "status")
        if status in ("done", "archived", None):
            continue
        if bucket == "stale_home":
            old = str(item.get("workspace") or "")
            new, kind = _build_workspace(old, exists)
            actions.append({
                "bucket": "stale_home", "board": board, "task_id": tid,
                "op": "update_workspace", "old": old, "new": new,
                "workspace_kind": "scratch" if new is None else "worktree",
                "reason": f"stale home ({kind})",
            })
        elif bucket == "missing_profile":
            assignee = str(item.get("assignee") or "")
            target = ("worker-base" if assignee in GENERIC_OWNERS
                      else PROFILE_MAP.get(assignee))
            if target and target in profiles:
                actions.append({
                    "bucket": "missing_profile", "board": board,
                    "task_id": tid, "op": "update_assignee",
                    "old": assignee, "new": target,
                    "reason": f"missing profile {assignee} -> {target}",
                })
            elif assignee not in profiles and assignee not in GENERIC_OWNERS:
                actions.append({
                    "bucket": "missing_profile", "board": board,
                    "task_id": tid, "op": "review",
                    "old": assignee, "reason": "specialised profile missing",
                })
        elif bucket == "missing_workspace":
            if status != "ready":
                continue
            if (board, tid) in stale_home_keys:
                continue  # the stale-home action already resolves the path
            if board not in dispatch:
                continue  # do not churn non-dispatched boards
            old = str(item.get("workspace_path") or item.get("workspace") or "")
            new, kind = _build_workspace(old, exists)
            actions.append({
                "bucket": "missing_workspace", "board": board,
                "task_id": tid, "op": "update_workspace", "old": old,
                "new": new,
                "workspace_kind": "scratch" if new is None else "worktree",
                "reason": f"missing workspace ({kind})",
            })

    for item in report.get("reviews") or []:
        board, tid = item.get("board"), item.get("task_id")
        bucket = item.get("bucket")
        title = str(item.get("title") or "")
        db = _board_db(board, root)
        if bucket == "tracking" and DEAD_TITLE.search(title):
            if not _active_relative(db, tid):
                actions.append({
                    "bucket": "tracking", "board": board, "task_id": tid,
                    "op": "archive", "reason": "explicit dead tracking title",
                    "title": title,
                })
        elif bucket == "stale_ready":
            age = float(item.get("age_days") or 0)
            idle = float(item.get("idle_days") or 0)
            board_pol = (cfg.get("archive_stale_boards") or {}).get(board) or {}
            min_age = float(board_pol.get("min_age_days", cfg["stale_ready_days"]))
            min_idle = float(board_pol.get("min_idle_days", cfg["stale_idle_days"]))
            board_ok = (board in (cfg.get("archive_stale_boards") or {})
                        or board not in dispatch)
            if (age >= min_age and idle >= min_idle and board_ok
                    and not _active_relative(db, tid)):
                actions.append({
                    "bucket": "stale_ready", "board": board, "task_id": tid,
                    "op": "archive",
                    "reason": f"stale ready ({age:.0f}d/{idle:.0f}d idle)",
                    "title": title,
                })
        elif bucket == "parents_done":
            block_kind = task_field(db, tid, "block_kind")
            if block_kind in (None, "", "completion") and not LIVE_TITLE.search(title):
                if not _has_open_parent(db, tid):
                    actions.append({
                        "bucket": "parents_done", "board": board,
                        "task_id": tid, "op": "unblock",
                        "reason": "all parents done",
                        "title": title,
                    })
    return actions


def task_field(db: Path, task_id: str, field: str):
    if field not in ("status", "block_kind", "assignee", "workspace_path"):
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute(f"SELECT {field} FROM tasks WHERE id=?",
                          (task_id,)).fetchone()
        con.close()
        return row[0] if row else None
    except Exception:
        return None


def _has_open_parent(db: Path, task_id: str) -> bool:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT t.status FROM task_links l JOIN tasks t ON t.id=l.parent_id "
            "WHERE l.child_id=?", (task_id,)).fetchall()
        con.close()
        return any(r[0] not in ("done", "archived") for r in rows)
    except Exception:
        return True


def _backup(boards: set[str], board_root: Path | None = None) -> Path | None:
    if not boards:
        return None
    d = Path(BACKUPS) / f"triage-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    try:
        d.mkdir(parents=True, exist_ok=True)
        for board in sorted(boards):
            src = _board_db(board, board_root)
            if src.exists():
                shutil.copy2(src, d / f"{board}.db")
        return d
    except Exception:
        return None


def _cli(board: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, *args],
        capture_output=True, text=True, timeout=90)


def apply_actions(actions: list[dict], *, board_root: Path | None = None,
                  audit: Path | None = None, apply: bool = False,
                  limit: int | None = None, run_cli=None, persist=None,
                  now: float | None = None) -> list[dict]:
    now = now or time.time()
    audit_p = Path(audit or AUDIT)
    boards = {a["board"] for a in actions if a.get("board")}
    backup = _backup(boards, board_root) if apply else None
    done = []
    for action in actions:
        if action.get("op") == "review":
            done.append({**action, "status": "review"})
            continue
        if limit is not None and len([d for d in done if d.get("status") == "applied"]) >= limit:
            break
        if not apply:
            done.append({**action, "status": "would-apply"})
            continue
        status, error = "applied", None
        try:
            if action["op"] in ("update_workspace", "update_assignee"):
                db = _board_db(action["board"], board_root)
                con = sqlite3.connect(str(db), timeout=20)
                if action["op"] == "update_workspace":
                    con.execute(
                        "UPDATE tasks SET workspace_path=?, workspace_kind=? "
                        "WHERE id=?",
                        (action.get("new"), action.get("workspace_kind"),
                         action["task_id"]))
                else:
                    con.execute("UPDATE tasks SET assignee=? WHERE id=?",
                                (action.get("new"), action["task_id"]))
                con.commit()
                con.close()
            elif action["op"] == "archive":
                (run_cli or _cli)(action["board"], "comment", action["task_id"],
                                  f"backlog-repair: {action.get('reason')}")
                proc = (run_cli or _cli)(action["board"], "archive",
                                         action["task_id"])
                if getattr(proc, "returncode", 0) != 0:
                    raise RuntimeError(getattr(proc, "stderr", "")[:200])
            elif action["op"] == "unblock":
                proc = (run_cli or _cli)(action["board"], "unblock",
                                         action["task_id"], "--reason",
                                         f"backlog-repair: {action.get('reason')}")
                if getattr(proc, "returncode", 0) != 0:
                    raise RuntimeError(getattr(proc, "stderr", "")[:200])
        except Exception as exc:  # noqa: BLE001
            status, error = "error", str(exc)[:300]
        rec = {**action, "status": status, "ts": now}
        if error:
            rec["error"] = error
        if backup:
            rec["backup"] = str(backup)
        try:
            audit_p.parent.mkdir(parents=True, exist_ok=True)
            with audit_p.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:
            pass
        if persist:
            persist(rec)
        done.append(rec)
    return done


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Apply deterministic backlog repairs")
    ap.add_argument("--report", default=str(REPORT))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--bucket", default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = _read(Path(args.report), {})
    if not report:
        raise SystemExit(f"no report at {args.report}; run backlog_triage.py first")
    actions = build_actions(report, cfg=load_policy())
    if args.bucket:
        wanted = {b.strip() for b in args.bucket.split(",") if b.strip()}
        actions = [a for a in actions if a["bucket"] in wanted]
    done = apply_actions(actions, apply=args.apply, limit=args.limit)
    summary = {}
    for rec in done:
        key = f"{rec['bucket']}:{rec['status']}"
        summary[key] = summary.get(key, 0) + 1
    if args.json:
        print(json.dumps({"summary": summary, "actions": done}, indent=1,
                         default=str))
    else:
        print(" ".join(f"{k}={v}" for k, v in sorted(summary.items())))
        if not args.apply:
            print("dry-run; pass --apply to execute")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
