#!/usr/bin/env python3
"""Repair the multi-repo contextvm-services board (one-off, audited)."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path

BOARD = "contextvm-services"
ROOT = Path(os.path.expanduser("~/.hermes/kanban/boards")) / BOARD
DB = ROOT / "kanban.db"
REPO_ROOT = Path(os.path.expanduser("~/repos"))
TS = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
BACKUP = Path(os.path.expanduser("~/.hermes/bot/backups")) / f"contextvm-repair-{TS}"
AUDIT = Path(os.path.expanduser("~/.hermes/bot/contextvm_repair_audit.jsonl"))

TITLE_REPOS = (
    ("cvm-registry", "cvm-registry"),
    ("cvm-orders", "cvm-orders"),
    ("cvm-service-kit", "cvm-service-kit"),
    ("nosms", "nosms"),
    ("whatsapp", "nosms"),
    ("cashu.me", "cashu-me"),
    ("cvm-pwa", "cvm-orders"),
)
GENERIC_REPOS = (
    ("facilitator console", "cvm-orders"),
    ("order api", "cvm-orders"),
    ("settlement", "cvm-orders"),
    ("lookslikepan", "cvm-orders"),
    ("console", "cvm-orders"),
    ("pwa", "cvm-orders"),
    ("s1 venue adapter", "contextvm-services"),
    ("venue adapter", "contextvm-services"),
    ("g7 menu", "contextvm-services"),
)
NO_REPO = ("node-b", "node-d", "vps-infra", "vps2", "vps3")


def infer_repo(workspace: str, title: str) -> str:
    low = (title or "").lower()
    for key, repo in TITLE_REPOS:
        if key in low:
            return repo
    for key, repo in GENERIC_REPOS:
        if key in low:
            return repo
    if any(k in low for k in NO_REPO):
        return ""
    wp = workspace or ""
    if "/.worktrees/" in wp:
        base = wp.split("/.worktrees/")[0].rstrip("/")
        name = base.split("/")[-1] if base else ""
        if name:
            return name
    m = re.search(r"/repos/([^/]+)", wp)
    if m:
        return m.group(1)
    return "contextvm-services"


def main() -> int:
    BACKUP.mkdir(parents=True, exist_ok=True)
    shutil.copy2(DB, BACKUP / "contextvm-services.db")
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    tasks = [dict(r) for r in con.execute(
        "SELECT id,status,block_kind,title,workspace_path,workspace_kind "
        "FROM tasks WHERE status NOT IN ('done','archived')")]
    parents: dict[str, list[str]] = {}
    for r in con.execute("SELECT parent_id,child_id FROM task_links"):
        parents.setdefault(r["child_id"], []).append(r["parent_id"])
    status = {r["id"]: r["status"] for r in con.execute("SELECT id,status FROM tasks")}

    changed = []
    triage_restored = []
    blocked_promoted = []
    for t in tasks:
        tid = t["id"]
        title = t["title"] or ""
        old_wp = t["workspace_path"] or ""
        repo = infer_repo(old_wp, title)
        new_wp = old_wp
        new_kind = t["workspace_kind"]
        if not old_wp or not os.path.exists(old_wp):
            root = REPO_ROOT / repo if repo else None
            if root and root.is_dir():
                new_wp, new_kind = str(root), "worktree"
            else:
                new_wp, new_kind = None, "scratch"
        status_changed = False
        if t["status"] == "triage":
            new_status = "ready"
            triage_restored.append(tid)
            status_changed = True
        elif (t["status"] == "blocked"
              and t["block_kind"] in (None, "completion")
              and parents.get(tid)
              and all(status.get(p) in ("done", "archived")
                      for p in parents[tid])
              and new_wp):
            new_status = "ready"
            blocked_promoted.append(tid)
            status_changed = True
        else:
            new_status = t["status"]

        fields, values = [], []
        if new_wp != old_wp:
            fields.append("workspace_path=?")
            values.append(new_wp)
        if new_kind != t["workspace_kind"]:
            fields.append("workspace_kind=?")
            values.append(new_kind)
        if status_changed:
            fields += ["status=?", "block_kind=?", "claim_lock=?",
                       "claim_expires=?", "current_run_id=?", "worker_pid=?"]
            values += [new_status, None, None, None, None, None]
        elif t["status"] in ("ready", "todo") and t["block_kind"] is not None:
            fields.append("block_kind=?")
            values.append(None)
        if fields:
            values.append(tid)
            con.execute("UPDATE tasks SET " + ", ".join(fields) + " WHERE id=?",
                        tuple(values))
            con.execute(
                "INSERT INTO task_comments(task_id,author,body,created_at) "
                "VALUES(?,?,?,?)",
                (tid, "triage",
                 f"contextvm repair: workspace {old_wp!r} -> {new_wp!r} "
                 f"({new_kind}); status {t['status']} -> {new_status}",
                 int(time.time())))
            changed.append({
                "ts": time.time(), "task_id": tid, "repo": repo,
                "old_status": t["status"], "new_status": new_status,
                "old_workspace": old_wp, "new_workspace": new_wp,
                "new_kind": new_kind, "title": title[:200],
            })
    con.commit()
    con.close()
    with AUDIT.open("a", encoding="utf-8") as fh:
        for rec in changed:
            fh.write(json.dumps(rec) + "\n")
    print(f"backup={BACKUP}")
    print(f"active={len(tasks)} changed={len(changed)} "
          f"triage_restored={len(triage_restored)} "
          f"blocked_promoted={len(blocked_promoted)}")
    print("triage", triage_restored)
    print("blocked", blocked_promoted)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
