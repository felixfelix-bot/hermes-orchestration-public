#!/usr/bin/env python3
"""kev_attribution — map API calls to board/task for Kev outcomes.

Resolution order per call:
  1. ``kanban:<board>:<task>`` session id (local task-scoped session)
  2. ``fleet:<node>:<task>:<lease>`` session id (coordinator executor)
  3. ``auto:<pid>-...`` session id -> PID map
  4. caller PID -> PID map (local fallback)

PID maps:
  * ~/.hermes/bot/worker_runs.jsonl         (local crash wrapper)
  * ~/.hermes/bot/remote_worker_runs.jsonl  (owner-collected executor PIDs)

Writes state/fleet/kev_task_calls.jsonl. Never writes routing state.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from statistics import median

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
USAGE = BOT / "zai_usage.db"
LOCAL_MAP = BOT / "worker_runs.jsonl"
REMOTE_MAP = BOT / "remote_worker_runs.jsonl"
OUT = HERMES / "state" / "fleet" / "kev_task_calls.jsonl"
COSTS_OUT = HERMES / "state" / "fleet" / "kev_model_costs.json"


def _read_lines(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def _pid_map() -> dict[int, tuple[str, str, float]]:
    out: dict[int, tuple[str, str, float]] = {}
    for path in (LOCAL_MAP, REMOTE_MAP):
        for d in _read_lines(path):
            try:
                pid = int(d.get("pid"))
            except (TypeError, ValueError):
                continue
            board, task = d.get("board"), d.get("task_id")
            if board and task:
                try:
                    ts = float(d.get("ts") or 0)
                except (TypeError, ValueError):
                    ts = 0.0
                out[pid] = (str(board), str(task), ts)
    return out


def _task_board() -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        boards = [str(b) for b in (json.loads(POLICY.read_text()).get("boards") or [])]
    except Exception:
        boards = []
    for board in boards:
        db = KANBAN / board / "kanban.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            for (tid,) in con.execute("SELECT id FROM tasks"):
                out.setdefault(str(tid), board)
            con.close()
        except Exception:
            continue
    return out


def _pid_hit(pid: int, call_ts: float, pid_map: dict):
    hit = pid_map.get(pid)
    if not hit:
        return None
    board, task, ts = hit
    # PID reuse guard: the call must be at/after the spawn and within 24h.
    if ts and (call_ts < ts - 60 or call_ts > ts + 86400):
        return None
    return board, task, "pid"


def _split(session_id: str, caller: str, pid_map: dict, task_board: dict,
           call_ts: float = 0.0):
    sid = str(session_id or "")
    if sid.startswith("kanban:"):
        parts = sid.split(":", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return parts[1], parts[2], "session"
    if sid.startswith("fleet:"):
        parts = sid.split(":")
        if len(parts) >= 3:
            task = parts[2]
            board = task_board.get(task)
            if board:
                return board, task, "session"
    if sid.startswith("auto:"):
        rest = sid[len("auto:"):]
        pid = rest.split("-", 1)[0]
        if pid.isdigit():
            hit = _pid_hit(int(pid), call_ts, pid_map)
            if hit:
                return hit
    first = str(caller or "").split(" ", 1)[0]
    if first.isdigit():
        hit = _pid_hit(int(first), call_ts, pid_map)
        if hit:
            return hit
    return None, None, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=168)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--costs-out", default=str(COSTS_OUT))
    args = ap.parse_args()
    since = time.time() - args.hours * 3600
    pid_map = _pid_map()
    task_board = _task_board()
    if not USAGE.exists():
        print(json.dumps({"calls": 0, "matched": 0, "unmatched": 0,
                          "error": "usage db missing"}))
        return 0
    con = sqlite3.connect(f"file:{USAGE}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT ts,session_id,caller,model,key_name,total_tokens,cost_usd,"
        "status_code,completion_tokens,duration_ms,error "
        "FROM api_calls WHERE ts>=?", (since,)).fetchall()
    con.close()
    agg: dict[tuple[str, str], dict] = {}
    model_agg: dict[str, dict] = {}
    matched = unmatched = 0
    by_method = defaultdict(int)
    for r in rows:
        m = model_agg.setdefault(str(r["model"] or "(none)"), {
            "model": str(r["model"] or "(none)"), "calls": 0, "tokens": 0,
            "cost_usd": 0.0, "empty": 0, "errors": 0, "latency": [],
        })
        m["calls"] += 1
        m["tokens"] += int(r["total_tokens"] or 0)
        m["cost_usd"] += float(r["cost_usd"] or 0)
        if r["status_code"] == 200 and (r["completion_tokens"] or 0) == 0:
            m["empty"] += 1
        if (r["status_code"] or 0) >= 400 or r["error"]:
            m["errors"] += 1
        if r["duration_ms"] is not None:
            m["latency"].append(float(r["duration_ms"]))
        board, task, method = _split(r["session_id"], r["caller"],
                                     pid_map, task_board, r["ts"])
        if not board or not task:
            unmatched += 1
            continue
        matched += 1
        by_method[method] += 1
        key = (board, task)
        a = agg.setdefault(key, {
            "board": board, "task_id": task, "calls": 0, "tokens": 0,
            "cost_usd": 0.0, "empty": 0, "errors": 0, "latency": [],
            "models": set(), "keys": set(), "first_ts": None, "last_ts": None,
            "methods": set(),
        })
        a["calls"] += 1
        a["tokens"] += int(r["total_tokens"] or 0)
        a["cost_usd"] += float(r["cost_usd"] or 0)
        if r["status_code"] == 200 and (r["completion_tokens"] or 0) == 0:
            a["empty"] += 1
        if (r["status_code"] or 0) >= 400 or r["error"]:
            a["errors"] += 1
        if r["duration_ms"] is not None:
            a["latency"].append(float(r["duration_ms"]))
        if r["model"]:
            a["models"].add(str(r["model"]))
        if r["key_name"]:
            a["keys"].add(str(r["key_name"]))
        a["methods"].add(method)
        a["first_ts"] = r["ts"] if a["first_ts"] is None else min(a["first_ts"], r["ts"])
        a["last_ts"] = r["ts"] if a["last_ts"] is None else max(a["last_ts"], r["ts"])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for (board, task), a in agg.items():
        lines.append(json.dumps({
            "board": board, "task_id": task, "calls": a["calls"],
            "tokens": a["tokens"], "cost_usd": round(a["cost_usd"], 6),
            "empty": a["empty"], "errors": a["errors"],
            "latency_p50_ms": median(a["latency"]) if a["latency"] else None,
            "models": sorted(a["models"]), "keys": sorted(a["keys"]),
            "methods": sorted(a["methods"]),
            "first_ts": a["first_ts"], "last_ts": a["last_ts"],
            "cost_source": "kev_task_calls",
        }, separators=(",", ":")))
    OUT.write_text("\n".join(lines) + ("\n" if lines else ""))
    models = []
    for m in model_agg.values():
        models.append({
            "model": m["model"], "calls": m["calls"], "tokens": m["tokens"],
            "cost_usd": round(m["cost_usd"], 6), "empty": m["empty"],
            "errors": m["errors"],
            "latency_p50_ms": median(m["latency"]) if m["latency"] else None,
        })
    cost_path = Path(args.costs_out)
    cost_path.parent.mkdir(parents=True, exist_ok=True)
    cost_path.write_text(json.dumps(
        {"generated_at": time.time(), "hours": args.hours,
         "models": sorted(models, key=lambda x: -x["calls"])}, indent=1))
    summary = {"calls": len(rows), "matched": matched, "unmatched": unmatched,
               "tasks": len(agg), "by_method": dict(by_method),
               "pid_map": len(pid_map), "out": str(OUT),
               "costs_out": str(cost_path)}
    print(json.dumps(summary, indent=2) if args.json else summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
