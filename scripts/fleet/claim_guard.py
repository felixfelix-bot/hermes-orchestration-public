#!/usr/bin/env python3
"""claim_guard.py — park cards that are stuck in a claim/reclaim loop.

A card with many `claimed` events in a short window is not making progress; it
is burning worker slots and tokens. When a card crosses the threshold:

  * reclaim it if it is running,
  * block it as `needs_input` with a clear reason,
  * release any matching coordinator lease.

Usage:
  claim_guard.py [--dry-run] [--apply] [--threshold 3] [--hours 24]
                 [--all-boards] [--json]

Exit 0 on a clean scan; 1 only on a hard error.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
LOG = HERMES / "bot" / "claim_guard.jsonl"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", HERMES / "hermes-agent" / "venv" / "bin" / "hermes"))
COORDINATOR = os.environ.get("COORDINATOR_SERVER", "http://node-f.fips:9110")
DEFAULT_THRESHOLD = int(os.environ.get("CLAIM_GUARD_THRESHOLD", "3"))
DEFAULT_HOURS = float(os.environ.get("CLAIM_GUARD_HOURS", "24"))


def _ts(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return _dt.datetime.strptime(text, fmt).timestamp()
        except ValueError:
            pass
    try:
        return _dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def boards(all_boards: bool = False) -> list[str]:
    if all_boards:
        return sorted(p.parent.name for p in BOARDS.glob("*/kanban.db"))
    try:
        data = json.loads(POLICY.read_text())
        return [str(b) for b in (data.get("boards") or [])]
    except Exception:
        return sorted(p.parent.name for p in BOARDS.glob("*/kanban.db"))


def claim_counts(db: Path, cutoff: float) -> Counter:
    counts: Counter = Counter()
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = c.execute(
            "SELECT task_id, created_at FROM task_events WHERE kind='claimed'"
        ).fetchall()
        c.close()
    except Exception:
        return counts
    for task_id, created_at in rows:
        ts = _ts(created_at)
        if ts is not None and ts >= cutoff:
            counts[str(task_id)] += 1
    return counts


def open_tasks(db: Path) -> dict[str, dict]:
    out = {}
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        c.row_factory = sqlite3.Row
        for r in c.execute(
                "SELECT id,title,status,model_override,worker_pid "
                "FROM tasks WHERE status IN ('ready','running')"):
            out[str(r["id"])] = dict(r)
        c.close()
    except Exception:
        pass
    return out


def _hermes(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(HERMES_BIN), *args], capture_output=True,
                          text=True, timeout=120)


def _release_leases(board: str, task_id: str) -> list[str]:
    released = []
    try:
        with urllib.request.urlopen(f"{COORDINATOR}/v1/status", timeout=8) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return released
    prefix = f"{board}/{task_id}"
    for lease in data.get("leases") or []:
        if lease.get("status") != "active":
            continue
        if str(lease.get("chain_id") or "").startswith(prefix):
            lid = lease.get("id")
            if not lid:
                continue
            try:
                req = urllib.request.Request(
                    f"{COORDINATOR}/v1/lease/{lid}/release",
                    data=b"{}", headers={"Content-Type": "application/json"},
                    method="POST")
                with urllib.request.urlopen(req, timeout=8) as r:
                    r.read()
                released.append(str(lid))
            except Exception:
                pass
    return released


def _log(rec: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except OSError:
        pass


def parent_gates(db: Path) -> dict[str, tuple[str, str]]:
    """Child -> (parent, parent_status) for parents that are not done.

    An archived parent means the parent was cancelled, so the child is gated
    too. This is the dependency check the dispatcher was missing.
    """
    out: dict[str, tuple[str, str]] = {}
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = c.execute(
            "SELECT l.child_id, l.parent_id, p.status "
            "FROM task_links l JOIN tasks p ON p.id=l.parent_id "
            "JOIN tasks ch ON ch.id=l.child_id "
            "WHERE ch.status IN ('ready','running')"
        ).fetchall()
        c.close()
    except Exception:
        return out
    for child, parent, status in rows:
        if str(status) != "done":
            out[str(child)] = (str(parent), str(status))
    return out


def run(apply: bool = False, threshold: int = DEFAULT_THRESHOLD,
        hours: float = DEFAULT_HOURS, all_boards: bool = False) -> list[dict]:
    cutoff = time.time() - max(0.1, hours) * 3600
    findings: list[dict] = []
    for board in boards(all_boards):
        db = BOARDS / board / "kanban.db"
        if not db.exists():
            continue
        counts = claim_counts(db, cutoff)
        deps = parent_gates(db)
        if not counts and not deps:
            continue
        tasks = open_tasks(db)
        candidates: dict[str, str] = {}
        for tid, count in counts.items():
            if count >= threshold:
                candidates[tid] = (f"claim guard: {count} claims in {hours:g}h "
                                   f"(threshold {threshold}); parked to stop "
                                   f"the loop")
        for child, (parent, status) in deps.items():
            candidates.setdefault(
                child, f"parent gate: {parent} is {status}; child must not start")
        for tid, reason in candidates.items():
            task = tasks.get(tid)
            if not task:
                continue
            count = counts.get(tid, 0)
            rec = {"ts": time.time(), "board": board, "task": tid,
                   "title": task.get("title"), "status": task.get("status"),
                   "claims": count, "threshold": threshold,
                   "reason": reason, "action": "would_park"}
            if apply:
                if task.get("status") == "running":
                    _hermes("kanban", "--board", board, "reclaim", tid,
                            "--reason", reason[:200])
                proc = _hermes("kanban", "--board", board, "block", tid,
                               reason, "--kind", "needs_input")
                rec["block_rc"] = proc.returncode
                rec["block_out"] = (proc.stdout or proc.stderr or "")[:300]
                rec["leases_released"] = _release_leases(board, tid)
                rec["action"] = "parked"
            findings.append(rec)
            _log(rec)
    return findings


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", default=True)
    g.add_argument("--apply", action="store_true")
    ap.add_argument("--threshold", type=int, default=DEFAULT_THRESHOLD)
    ap.add_argument("--hours", type=float, default=DEFAULT_HOURS)
    ap.add_argument("--all-boards", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    findings = run(apply=bool(args.apply), threshold=max(1, args.threshold),
                   hours=max(0.1, args.hours), all_boards=args.all_boards)
    if args.json:
        print(json.dumps(findings, indent=1))
    else:
        for f in findings:
            print(f"{f['action']:12} {f['board']}/{f['task']} "
                  f"claims={f['claims']} status={f['status']}")
        print(f"findings={len(findings)} apply={bool(args.apply)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
