#!/usr/bin/env python3
"""kev_outcome_join — join Kev decisions to task outcomes and model stats.

Sources:
  * kev_routing.jsonl (latest model decision per board/task)
  * kanban.db per board (status, duration, failures, block recurrences)
  * burn_attribution.db + zai_usage.db (task-attributed calls where available)
  * api_calls model-window fallback (explicitly labelled approximate)

Outputs:
  * state/fleet/kev_outcomes.jsonl  (one row per decision)
  * state/fleet/kev_history.json    (per task_class x model stats)

Usage:
  kev_outcome_join.py --hours 168 [--json]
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
ROUTING = BOT / "kev_routing.jsonl"
ATTR = BOT / "burn_attribution.db"
USAGE = BOT / "zai_usage.db"
OUT = HERMES / "state" / "fleet" / "kev_outcomes.jsonl"
HISTORY = HERMES / "state" / "fleet" / "kev_history.json"
TASK_CALLS = HERMES / "state" / "fleet" / "kev_task_calls.jsonl"
LIVE_COSTS = HERMES / "state" / "fleet" / "kev_model_costs.json"


def _latest_decisions() -> list[dict]:
    latest: dict[str, dict] = {}
    if not ROUTING.exists():
        return []
    for line in ROUTING.read_text().splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("kind") != "model":
            continue
        key = f"{d.get('board')}/{d.get('task_id')}"
        latest[key] = d
    return list(latest.values())


def _tasks(board: str) -> dict[str, dict]:
    db = KANBAN / board / "kanban.db"
    if not db.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id,status,created_at,started_at,completed_at,"
            "consecutive_failures,block_recurrences,max_retries,result,"
            "model_override FROM tasks").fetchall()
        con.close()
        return {r["id"]: dict(r) for r in rows}
    except Exception:
        return {}


def _live_costs() -> dict[str, dict]:
    try:
        data = json.loads(LIVE_COSTS.read_text())
    except Exception:
        return {}
    out = {}
    for m in data.get("models") or []:
        out[str(m.get("model"))] = {
            "calls": m.get("calls"), "tokens": m.get("tokens"),
            "cost_usd": m.get("cost_usd"), "empty": m.get("empty"),
            "errors": m.get("errors"),
            "latency_p50_ms": m.get("latency_p50_ms"),
            "served_models": [m.get("model")],
            "cost_source": "live_model_costs",
        }
    return out


def _task_calls() -> dict[str, dict]:
    out = {}
    if not TASK_CALLS.exists():
        return out
    for line in TASK_CALLS.read_text().splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("board") and d.get("task_id"):
            out[f"{d['board']}/{d['task_id']}"] = d
    return out


def _attributed(board: str, task_id: str) -> dict | None:
    if not ATTR.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{ATTR}?mode=ro", uri=True)
        con.execute("ATTACH DATABASE ? AS usage", (str(USAGE),))
        rows = con.execute(
            "SELECT a.call_id,a.model,a.cost_share,a.tokens_share,"
            "u.status_code,u.completion_tokens,u.duration_ms,u.error "
            "FROM attribution a LEFT JOIN usage.api_calls u ON u.id=a.call_id "
            "WHERE a.board=? AND a.task_id=?", (board, task_id)).fetchall()
        con.close()
    except Exception:
        return None
    if not rows:
        return None
    calls = len(rows)
    cost = sum(float(r[2] or 0) for r in rows)
    tokens = sum(float(r[3] or 0) for r in rows)
    empty = sum(1 for r in rows if r[4] == 200 and (r[5] or 0) == 0)
    errors = sum(1 for r in rows if (r[4] or 0) >= 400 or r[7])
    lat = [r[6] for r in rows if r[6] is not None]
    return {"calls": calls, "cost_usd": round(cost, 6),
            "tokens": int(tokens), "empty": empty, "errors": errors,
            "latency_p50_ms": median(lat) if lat else None,
            "served_models": sorted({r[1] for r in rows if r[1]}),
            "cost_source": "attribution"}


def _model_window(model: str, start: float | None, end: float | None,
                  max_s: float = 6 * 3600) -> dict | None:
    # Approximate fallback ONLY for a completed, bounded task window. A pending
    # task has no honest end; using "now" would sweep every other call for the
    # model and is exactly the overcounting this guard prevents.
    if not model or not start or not end or not USAGE.exists():
        return None
    try:
        if float(end) - float(start) > max_s:
            return None
    except (TypeError, ValueError):
        return None
    try:
        con = sqlite3.connect(f"file:{USAGE}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT status_code,completion_tokens,duration_ms,error,cost_usd,"
            "total_tokens FROM api_calls WHERE model=? AND ts>=? AND ts<=?",
            (model, start, end)).fetchall()
        con.close()
    except Exception:
        return None
    if not rows:
        return None
    calls = len(rows)
    cost = sum(float(r[4] or 0) for r in rows)
    tokens = sum(float(r[5] or 0) for r in rows)
    empty = sum(1 for r in rows if r[0] == 200 and (r[1] or 0) == 0)
    errors = sum(1 for r in rows if (r[0] or 0) >= 400 or r[3])
    lat = [r[2] for r in rows if r[2] is not None]
    return {"calls": calls, "cost_usd": round(cost, 6),
            "tokens": int(tokens), "empty": empty, "errors": errors,
            "latency_p50_ms": median(lat) if lat else None,
            "served_models": [model], "cost_source": "model_window"}


def _pct(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=168)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    since = time.time() - args.hours * 3600
    decisions = [d for d in _latest_decisions() if float(d.get("ts") or 0) >= since]
    task_cache: dict[str, dict] = {}
    tcalls = _task_calls()
    live_costs = _live_costs()
    outcomes: list[dict] = []
    for d in decisions:
        board, task_id = d.get("board"), d.get("task_id")
        if not board or not task_id:
            continue
        if board not in task_cache:
            task_cache[board] = _tasks(board)
        t = task_cache[board].get(task_id) or {}
        model = d.get("chosen_model") or ""
        start = t.get("started_at") or t.get("created_at")
        end = t.get("completed_at")
        stats = (tcalls.get(f"{board}/{task_id}")
                 or _attributed(board, task_id)
                 or live_costs.get(model)
                 or _model_window(model, start, end))
        status = t.get("status") or "unknown"
        rec = {
            "ts": d.get("ts"), "board": board, "task_id": task_id,
            "task_class": d.get("task_class"), "band": d.get("band"),
            "requested_band": d.get("requested_band"),
            "chosen_model": model or None, "priority": d.get("priority"),
            "status": status,
            "duration_s": (int(end - start) if start and end else None),
            "consecutive_failures": t.get("consecutive_failures"),
            "block_recurrences": t.get("block_recurrences"),
            "max_retries": t.get("max_retries"),
            "fallback_reason": d.get("fallback_reason"),
            "decision_source": d.get("decision_source"),
            "cache_hit": d.get("cache_hit"),
            "kev_confidence": d.get("kev_confidence"),
            "quality_margin": d.get("quality_margin"),
            "chosen_cost_per_m": d.get("chosen_cost_per_m"),
            "cheapest_eligible_cost": d.get("cheapest_eligible_cost"),
            "cost_delta": d.get("cost_delta"),
            "result_snippet": (str(t.get("result") or ""))[:300],
        }
        if stats:
            rec.update(stats)
        else:
            rec.update({"calls": None, "cost_usd": None, "tokens": None,
                        "empty": None, "errors": None,
                        "latency_p50_ms": None, "served_models": [],
                        "cost_source": "unavailable"})
        outcomes.append(rec)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text("\n".join(json.dumps(r, separators=(",", ":"), default=str)
                             for r in outcomes) + ("\n" if outcomes else ""))

    # ── per (task_class, model) history ─────────────────────────────────────
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in outcomes:
        if r.get("chosen_model"):
            groups[(r.get("task_class") or "general",
                    r["chosen_model"])].append(r)
    history: dict[str, dict[str, dict]] = defaultdict(dict)
    for (task_class, model), rows in groups.items():
        n = len(rows)
        done = sum(1 for r in rows if r["status"] == "done")
        blocked = sum(1 for r in rows if r["status"] == "blocked")
        failed = sum(1 for r in rows if r["status"] in ("failed", "cancelled"))
        calls = sum(r.get("calls") or 0 for r in rows)
        cost = sum(r.get("cost_usd") or 0 for r in rows)
        tokens = sum(r.get("tokens") or 0 for r in rows)
        empty = sum(r.get("empty") or 0 for r in rows)
        errors = sum(r.get("errors") or 0 for r in rows)
        lat = [r["latency_p50_ms"] for r in rows
               if r.get("latency_p50_ms") is not None]
        resolved = done + blocked + failed
        history[task_class][model] = {
            "decisions": n, "done": done, "blocked": blocked, "failed": failed,
            "resolved": resolved,
            "pending": n - resolved,
            # A pending card is not a failure. Rates use the resolved subset so
            # a model that is merely waiting in the queue is not penalised.
            "success_rate": _pct(done, resolved),
            "block_rate": _pct(blocked, resolved),
            "retry_rate": _pct(sum(1 for r in rows
                                   if (r.get("consecutive_failures") or 0) > 0), n),
            "calls": calls,
            "cost_usd": round(cost, 6),
            "tokens": tokens,
            "cost_per_mtok": (round(cost / tokens * 1e6, 5) if tokens else None),
            "empty_rate": _pct(empty, calls),
            "error_rate": _pct(errors, calls),
            "latency_p50_ms": median(lat) if lat else None,
            "cost_source": (rows[0].get("cost_source")
                            if rows and rows[0].get("cost_source") else None),
        }
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps({"generated_at": time.time(),
                                   "hours": args.hours,
                                   "history": history}, indent=1))

    summary = {"decisions": len(outcomes),
               "attributed": sum(1 for r in outcomes
                                 if r.get("cost_source") == "attribution"),
               "model_window": sum(1 for r in outcomes
                                   if r.get("cost_source") == "model_window"),
               "live_model_costs": sum(1 for r in outcomes
                                       if r.get("cost_source") == "live_model_costs"),
               "unavailable": sum(1 for r in outcomes
                                  if r.get("cost_source") == "unavailable"),
               "out": str(OUT), "history": str(HISTORY)}
    print(json.dumps(summary, indent=2) if args.json else summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
