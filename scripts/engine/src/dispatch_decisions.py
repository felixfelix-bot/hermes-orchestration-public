#!/usr/bin/env python3
"""dispatch_decisions.py — audit log + shadow report for dispatch selections.

The gate already makes a per-task decision; this module records it in
``zai_usage.db`` (best-effort) so we can answer:

  * which task classes/priorities are dispatching vs holding,
  * which model/lane was chosen and at what effective price,
  * whether the async classification cache was used,
  * what the candidate set looked like (counterfactual audit).

It never changes routing. Writes are fail-soft: a locked/corrupt DB cannot
block dispatch, and a missing table is created on first write.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_DB = Path.home() / ".hermes" / "bot" / "zai_usage.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS dispatch_decisions (
    ts REAL NOT NULL,
    board TEXT,
    task_id TEXT,
    task_type TEXT,
    task_class TEXT,
    priority TEXT,
    urgency TEXT,
    can_dispatch INTEGER,
    reason TEXT,
    chosen_model TEXT,
    chosen_lane TEXT,
    effective_price REAL,
    ceiling REAL,
    candidate_set TEXT,
    classification_source TEXT,
    all_inf INTEGER,
    deliverable INTEGER,
    forecast_hours TEXT
);
CREATE INDEX IF NOT EXISTS idx_dispatch_decisions_ts
    ON dispatch_decisions(ts);
"""


def _jsonify(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True)
    except Exception:
        return str(value)


def log_dispatch_decision(
    *,
    board: str | None = None,
    task_id: str | None = None,
    task_type: str | None = None,
    task_class: str | None = None,
    priority: str | None = None,
    urgency: str | None = None,
    can_dispatch: bool | None = None,
    reason: str | None = None,
    chosen_model: str | None = None,
    chosen_lane: str | None = None,
    effective_price: float | None = None,
    ceiling: float | None = None,
    candidate_set: Any = None,
    classification_source: str | None = None,
    all_inf: bool | None = None,
    deliverable: bool | None = None,
    forecast_hours: Any = None,
    db_path: str | os.PathLike | None = None,
    now: float | None = None,
) -> bool:
    """Best-effort insert. Returns True on write, False on any failure."""
    p = Path(db_path or DEFAULT_DB).expanduser()
    try:
        con = sqlite3.connect(p, timeout=2)
        con.executescript(SCHEMA)
        con.execute(
            """INSERT INTO dispatch_decisions
               (ts, board, task_id, task_type, task_class, priority, urgency,
                can_dispatch, reason, chosen_model, chosen_lane,
                effective_price, ceiling, candidate_set, classification_source,
                all_inf, deliverable, forecast_hours)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (float(now if now is not None else time.time()),
             board, task_id, task_type, task_class, priority, urgency,
             None if can_dispatch is None else int(bool(can_dispatch)),
             reason, chosen_model, chosen_lane, effective_price, ceiling,
             _jsonify(candidate_set), classification_source,
             None if all_inf is None else int(bool(all_inf)),
             None if deliverable is None else int(bool(deliverable)),
             _jsonify(forecast_hours)))
        con.commit()
        con.close()
        return True
    except Exception:
        return False


def _n(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def summarize(db_path: str | os.PathLike | None = None, hours: float = 24.0,
              now: float | None = None) -> dict:
    """Aggregate recent decisions; empty/absent DB returns zeroed stats."""
    p = Path(db_path or DEFAULT_DB).expanduser()
    since = float(now if now is not None else time.time()) - hours * 3600
    out: dict = {"hours": hours, "total": 0, "allow": 0, "hold": 0,
                 "cache_hits": 0, "fallbacks": 0, "cache_hit_rate": 0.0,
                 "by_class": {}, "by_model": {}, "by_priority": {},
                 "avg_candidates": 0.0, "avg_price": None}
    if not p.exists():
        return out
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM dispatch_decisions WHERE ts >= ? ORDER BY ts",
            (since,)).fetchall()
        con.close()
    except Exception:
        return out

    total = allow = cache_hits = fallbacks = 0
    cand_total = 0
    price_sum = 0.0
    price_n = 0
    by_class: dict = {}
    by_model: dict = {}
    by_priority: dict = {}

    def bump(d: dict, key: str, **extra):
        k = key or "unknown"
        item = d.setdefault(k, {"count": 0, "allow": 0, "hold": 0,
                                "avg_price": None})
        item["count"] += 1
        if extra.get("can_dispatch"):
            item["allow"] += 1
        else:
            item["hold"] += 1
        if extra.get("price") is not None:
            prev = item.get("avg_price")
            n = item["count"]
            item["avg_price"] = round(
                ((prev or 0.0) * (n - 1) + extra["price"]) / n, 6)
        return item

    for r in rows:
        total += 1
        allow += _n(r["can_dispatch"])
        src = r["classification_source"] or ""
        if src == "cache":
            cache_hits += 1
        elif src:
            fallbacks += 1
        try:
            cs = json.loads(r["candidate_set"] or "[]")
            if isinstance(cs, list):
                cand_total += len(cs)
        except Exception:
            pass
        price = r["effective_price"]
        if isinstance(price, (int, float)):
            price_sum += float(price)
            price_n += 1
        extra = {"can_dispatch": bool(r["can_dispatch"]), "price": price}
        bump(by_class, r["task_class"] or r["task_type"], **extra)
        bump(by_model, r["chosen_model"], **extra)
        bump(by_priority, r["priority"], **extra)

    out.update({
        "total": total,
        "allow": allow,
        "hold": total - allow,
        "cache_hits": cache_hits,
        "fallbacks": fallbacks,
        "cache_hit_rate": round(cache_hits / total, 3) if total else 0.0,
        "by_class": by_class,
        "by_model": by_model,
        "by_priority": by_priority,
        "avg_candidates": round(cand_total / total, 2) if total else 0.0,
        "avg_price": round(price_sum / price_n, 6) if price_n else None,
    })
    return out


def _main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Dispatch decision shadow report")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = summarize(args.db, args.hours)
    if args.json:
        print(json.dumps(report, indent=1))
        return 0
    print(f"dispatch decisions ({report['hours']:.0f}h): total={report['total']} "
          f"allow={report['allow']} hold={report['hold']} "
          f"cache_hit_rate={report['cache_hit_rate']:.0%}")
    for label in ("by_class", "by_priority", "by_model"):
        print(f"{label}:")
        for key, val in sorted(report[label].items()):
            print(f"  {key}: n={val['count']} allow={val['allow']} "
                  f"hold={val['hold']} avg_price={val['avg_price']}")
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_main(sys.argv[1:]))
