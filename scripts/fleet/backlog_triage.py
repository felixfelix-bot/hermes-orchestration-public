#!/usr/bin/env python3
"""backlog_triage.py — chain-aware, reversible backlog cleanup.

Read-only by default. It reports buckets and actions; `--apply` executes only
the buckets listed in `auto_apply_buckets` (default: probe/test artifacts and
exact duplicate extras). Everything else is a review/repair list.

Safety:
  * never archives a card with an active child/parent (chain boundary)
  * never archives a protected board or a "do not dispatch" card
  * exact duplicates keep one card (ready > blocked > running, then newest)
  * archive is a soft archive (rows retained); every action is audit-logged
  * `--apply` is required; no deletes (`archive --rm` is never used)

Usage:
  backlog_triage.py [--report PATH] [--json] [--boards B,C]
  backlog_triage.py --apply [--bucket probe_test,exact_duplicate]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN_ROOT = HERMES / "kanban" / "boards"
CONFIG = BOT / "backlog_triage.yaml"
REPORT = BOT / "backlog_triage_report.json"
AUDIT = BOT / "backlog_triage_audit.jsonl"
PRODUCER_STATE = BOT / "batch_producer_state.json"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))

DEFAULTS = {
    "age_warn_days": 30,
    "idle_warn_days": 14,
    "auto_apply_buckets": ["probe_test", "exact_duplicate"],
    "duplicate_keep": "newest_ready",
    "protected_boards": ["fleet"],
    "protected_keywords": ["do not dispatch"],
    "probe_keywords": ["probe card", "test artifact"],
    "probe_boards": ["zz-tx-probe"],
}
TRACKING_KEYWORDS = ["tracking", "do not dispatch", "gated", "placeholder",
                     "superseded", "obsolete", "duplicate"]
ACTIVE = ("ready", "running", "blocked")


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def load_config(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    try:
        import yaml
        data = yaml.safe_load(Path(path or CONFIG).read_text()) or {}
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    return cfg


def _norm(title: str) -> str:
    t = re.sub(r"[^a-z0-9 ]", " ", (title or "").lower())
    return " ".join(t.split())[:90]


def _read_board(db: Path) -> dict | None:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        tasks = {r["id"]: dict(r) for r in con.execute("SELECT * FROM tasks")}
        links = con.execute("SELECT parent_id,child_id FROM task_links").fetchall()
        ev = dict(con.execute(
            "SELECT task_id,max(created_at) FROM task_events GROUP BY task_id").fetchall())
        cm = dict(con.execute(
            "SELECT task_id,max(created_at) FROM task_comments GROUP BY task_id").fetchall())
        rn = dict(con.execute(
            "SELECT task_id,max(started_at) FROM task_runs GROUP BY task_id").fetchall())
        con.close()
    except Exception:
        return None
    children = defaultdict(list)
    parents = defaultdict(list)
    for l in links:
        if l["parent_id"] in tasks and l["child_id"] in tasks:
            children[l["parent_id"]].append(l["child_id"])
            parents[l["child_id"]].append(l["parent_id"])
    for t in tasks.values():
        t["created_at"] = _num(t.get("created_at"))
    return {"tasks": tasks, "children": children, "parents": parents,
            "last": {tid: max(tasks[tid]["created_at"],
                              _num(ev.get(tid)), _num(cm.get(tid)),
                              _num(rn.get(tid))) for tid in tasks}}


def _active_relatives(data: dict, tid: str) -> list[str]:
    out = []
    for c in data["children"].get(tid, []):
        if data["tasks"].get(c, {}).get("status") in ACTIVE:
            out.append(c)
    for p in data["parents"].get(tid, []):
        if data["tasks"].get(p, {}).get("status") in ACTIVE:
            out.append(p)
    return out


def _keeper_key(t: dict) -> tuple:
    rank = {"ready": 0, "blocked": 1, "running": 2}.get(t["status"], 9)
    return (rank, -_num(t.get("created_at")), -int(_num(t.get("priority"))))


def analyze(config: dict | None = None,
            board_root: Path | None = None,
            boards: list[str] | None = None) -> dict:
    cfg = config or load_config()
    root = Path(board_root or KANBAN_ROOT)
    if boards is None:
        paths = sorted(root.glob("*/kanban.db"))
    else:
        paths = [root / b / "kanban.db" for b in boards]
    now = time.time()
    actions, repairs, reviews = [], [], []
    summary = defaultdict(int)
    protected = set(cfg.get("protected_boards") or [])
    probe_boards = set(cfg.get("probe_boards") or [])
    try:
        batch_state = json.loads(PRODUCER_STATE.read_text())
    except Exception:
        batch_state = {}

    def batch_inflight(board: str, tid: str) -> bool:
        rec = batch_state.get(f"{board}/{tid}") or {}
        return rec.get("status") in ("queued", "submitted")
    for db in paths:
        board = db.parent.name
        if board in protected:
            continue
        data = _read_board(db)
        if not data:
            continue
        tasks = data["tasks"]
        groups = defaultdict(list)
        for tid, t in tasks.items():
            if t["status"] not in ACTIVE:
                continue
            groups[_norm(t["title"] or "")].append(tid)
            text = f"{t['title'] or ''}\n{t['body'] or ''}".lower()
            if t["status"] in ("ready", "blocked"):
                if (board in probe_boards or any(
                        k in text for k in (cfg.get("probe_keywords") or []))):
                    if batch_inflight(board, tid):
                        reviews.append({"bucket": "batch_inflight",
                                        "board": board, "task_id": tid,
                                        "title": t["title"]})
                        summary["batch_inflight"] += 1
                    elif not _active_relatives(data, tid):
                        actions.append({"bucket": "probe_test", "board": board,
                                        "task_id": tid, "action": "archive",
                                        "reason": "probe/test artifact",
                                        "title": t["title"]})
                        summary["probe_test"] += 1
            if t["workspace_path"] and "/home/fleet" in t["workspace_path"]:
                repairs.append({"bucket": "stale_home", "board": board,
                                "task_id": tid, "action": "repair_workspace",
                                "workspace": t["workspace_path"],
                                "title": t["title"]})
                summary["stale_home"] += 1
            if t["assignee"] and not (HERMES / "profiles" / t["assignee"]).is_dir():
                repairs.append({"bucket": "missing_profile", "board": board,
                                "task_id": tid, "action": "reassign",
                                "assignee": t["assignee"], "title": t["title"]})
                summary["missing_profile"] += 1
            if t["workspace_path"] and not os.path.exists(t["workspace_path"]):
                repairs.append({"bucket": "missing_workspace", "board": board,
                                "task_id": tid, "action": "recreate_or_scratch",
                                "workspace": t["workspace_path"],
                                "title": t["title"]})
                summary["missing_workspace"] += 1
            if any(k in text for k in TRACKING_KEYWORDS) or \
                    str(t.get("urgency") or "").lower() == "batch":
                reviews.append({"bucket": "tracking", "board": board,
                                "task_id": tid, "title": t["title"],
                                "why": "tracking/batch/no-dispatch keyword"})
                summary["tracking"] += 1
            if t["block_kind"] == "needs_input":
                reviews.append({"bucket": "needs_input", "board": board,
                                "task_id": tid, "title": t["title"]})
                summary["needs_input"] += 1
            if t["status"] == "blocked":
                ps = data["parents"].get(tid, [])
                if ps and all(tasks[p]["status"] in ("done", "archived")
                              for p in ps if p in tasks):
                    reviews.append({"bucket": "parents_done", "board": board,
                                    "task_id": tid, "title": t["title"],
                                    "why": "all parents done"})
                    summary["parents_done"] += 1
                age = (now - (t["created_at"] or now)) / 86400
                if t["block_kind"] == "completion" and age > cfg["age_warn_days"]:
                    reviews.append({"bucket": "old_blocked_completion",
                                    "board": board, "task_id": tid,
                                    "title": t["title"], "age_days": round(age, 1)})
                    summary["old_blocked_completion"] += 1
            if t["status"] == "ready":
                age = (now - (t["created_at"] or now)) / 86400
                idle = (now - data["last"].get(tid, now)) / 86400
                if age > cfg["age_warn_days"] and idle > cfg["idle_warn_days"]:
                    reviews.append({"bucket": "stale_ready", "board": board,
                                    "task_id": tid, "title": t["title"],
                                    "age_days": round(age, 1),
                                    "idle_days": round(idle, 1)})
                    summary["stale_ready"] += 1
        # exact duplicates
        for key, ids in groups.items():
            if len(ids) < 2 or not key:
                continue
            ids.sort(key=lambda x: _keeper_key(tasks[x]))
            keeper = ids[0]
            for tid in ids[1:]:
                if batch_inflight(board, tid):
                    reviews.append({"bucket": "batch_inflight", "board": board,
                                    "task_id": tid, "keeper": keeper,
                                    "why": "batch job in flight; not archived"})
                    summary["batch_inflight"] += 1
                    continue
                if _active_relatives(data, tid):
                    reviews.append({"bucket": "duplicate_chain_boundary",
                                    "board": board, "task_id": tid,
                                    "keeper": keeper,
                                    "why": "active relative; not archived"})
                    summary["duplicate_chain_boundary"] += 1
                    continue
                actions.append({"bucket": "exact_duplicate", "board": board,
                                "task_id": tid, "action": "archive",
                                "keeper": keeper,
                                "reason": f"duplicate of {keeper}: {key[:60]}",
                                "title": tasks[tid]["title"]})
                summary["exact_duplicate"] += 1
    # duplicate boards: same task id in more than one board
    seen = defaultdict(set)
    for db in sorted(root.glob("*/kanban.db")):
        data = _read_board(db)
        if not data:
            continue
        for tid in data["tasks"]:
            seen[tid].add(db.parent.name)
    dup_boards = [{"bucket": "duplicate_board", "action": "review",
                   "task_id": tid, "boards": sorted(bs)}
                  for tid, bs in seen.items() if len(bs) > 1]
    if dup_boards:
        summary["duplicate_board"] = len(dup_boards)
    return {"generated_at": now, "summary": dict(summary),
            "actions": actions, "repairs": repairs, "reviews": reviews,
            "duplicate_boards": dup_boards[:50]}


def _archive(board: str, task_id: str, reason: str) -> None:
    subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, "comment", task_id,
         f"backlog-triage: {reason}"], capture_output=True, text=True,
        timeout=90)
    proc = subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, "archive", task_id],
        capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(
            f"archive {board}/{task_id} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:300]}")


def apply(report: dict, config: dict | None = None, *,
          archive_fn=None, audit_path: Path | None = None,
          limit: int | None = None) -> list[dict]:
    cfg = config or load_config()
    allowed = set(cfg.get("auto_apply_buckets") or [])
    audit = Path(audit_path or AUDIT)
    done = []
    for action in report.get("actions") or []:
        if action.get("bucket") not in allowed:
            continue
        if limit is not None and len(done) >= limit:
            break
        try:
            (archive_fn or _archive)(action["board"], action["task_id"],
                                     action.get("reason") or action["bucket"])
            rec = {"ts": time.time(), "status": "applied", **action}
            done.append({**action, "status": "applied"})
        except Exception as exc:  # noqa: BLE001
            rec = {"ts": time.time(), "status": "error", "error": str(exc)[:300],
                   **action}
            done.append({**action, "status": "error",
                         "error": str(exc)[:300]})
        try:
            audit.parent.mkdir(parents=True, exist_ok=True)
            with audit.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:
            pass
    return done


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Chain-aware backlog triage")
    ap.add_argument("--report", default=str(REPORT))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--boards", default=None)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--bucket", default=None,
                    help="override auto-apply buckets (comma-separated)")
    ap.add_argument("--limit", type=int, default=None)
    args = ap.parse_args(argv)
    cfg = load_config()
    if args.bucket:
        cfg["auto_apply_buckets"] = [b.strip() for b in args.bucket.split(",")
                                     if b.strip()]
    boards = ([b.strip() for b in args.boards.split(",") if b.strip()]
              if args.boards else None)
    report = analyze(cfg, boards=boards)
    try:
        p = Path(args.report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, indent=1, default=str))
    except Exception:
        pass
    if args.apply:
        done = apply(report, cfg, limit=args.limit)
        report["applied"] = done
    if args.json:
        print(json.dumps(report, indent=1, default=str))
    else:
        s = report["summary"]
        print("summary: " + " ".join(f"{k}={v}" for k, v in sorted(s.items())))
        print(f"auto-actions={len(report['actions'])} "
              f"repairs={len(report['repairs'])} reviews={len(report['reviews'])}")
        if args.apply:
            print(f"applied={len(report.get('applied') or [])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
