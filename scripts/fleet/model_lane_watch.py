#!/usr/bin/env python3
"""model_lane_watch — 24h cost/health watch for the DeepSeek 1017/1214 lanes.

Reads zai_usage.db read-only and reports, per (lane, model):
  * calls, tokens, cost, realized $/Mtok
  * cache-hit ratio (cached prompt tokens / prompt tokens)
  * empty 200s (completion_tokens == 0)
  * 4xx/5xx errors

Exit 1 when the 1017 lane's empty-rate or error-rate exceeds the thresholds, so
a cron wrapper can alert. Never writes to the DB.

Usage:
  python3 scripts/fleet/model_lane_watch.py --hours 24
  python3 scripts/fleet/model_lane_watch.py --hours 24 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time

DB = os.path.expanduser("~/.hermes/bot/zai_usage.db")
MODELS = (
    "deepseek/deepseek-v4.1-flash-1214",
    "deepseek-v4.1-flash-1214",
    "deepseek/deepseek-v4.1-flash-1017",
    "deepseek-v4.1-flash-1017",
    "deepseek/deepseek-flash",
    "deepseek/deepseek-v4.1-flash",
    "deepseek-v4.1-flash",
    "deepseek-flash",
)


def _q(hours: int) -> list[dict]:
    since = time.time() - hours * 3600
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        placeholders = ",".join("?" for _ in MODELS)
        rows = con.execute(
            f"""
            SELECT key_name, model, COUNT(*) AS calls,
                   COALESCE(SUM(total_tokens), 0) AS tokens,
                   COALESCE(SUM(cost_usd), 0) AS cost,
                   COALESCE(SUM(cache_hit), 0) AS cached,
                   COALESCE(SUM(prompt_tokens), 0) AS prompt,
                   SUM(CASE WHEN status_code = 200
                             AND COALESCE(completion_tokens, 0) = 0
                            THEN 1 ELSE 0 END) AS empty,
                   SUM(CASE WHEN status_code >= 400 OR error IS NOT NULL
                            THEN 1 ELSE 0 END) AS errors
            FROM api_calls
            WHERE ts >= ? AND model IN ({placeholders})
            GROUP BY key_name, model
            ORDER BY tokens DESC
            """,
            (since, *MODELS),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--max-empty-rate", type=float, default=0.02)
    ap.add_argument("--max-error-rate", type=float, default=0.02)
    args = ap.parse_args()

    rows = _q(args.hours)
    out = {"hours": args.hours, "db": DB, "lanes": []}
    bad = []
    for r in rows:
        calls = max(1, r["calls"])
        tokens = r["tokens"] or 0
        prompt = r["prompt"] or 0
        rec = {
            "lane": r["key_name"],
            "model": r["model"],
            "calls": r["calls"],
            "tokens": tokens,
            "cost_usd": round(r["cost"] or 0.0, 6),
            "usd_per_mtok": round((r["cost"] or 0.0) / tokens * 1e6, 5)
            if tokens else None,
            "cache_hit_ratio": round((r["cached"] or 0) / prompt, 4)
            if prompt else None,
            "empty": r["empty"] or 0,
            "empty_rate": round((r["empty"] or 0) / calls, 4),
            "errors": r["errors"] or 0,
            "error_rate": round((r["errors"] or 0) / calls, 4),
        }
        out["lanes"].append(rec)
        if "1017" in r["model"] or "1214" in r["model"]:
            if rec["empty_rate"] > args.max_empty_rate:
                bad.append(f"{rec['lane']}/{rec['model']} empty_rate={rec['empty_rate']}")
            if rec["error_rate"] > args.max_error_rate:
                bad.append(f"{rec['lane']}/{rec['model']} error_rate={rec['error_rate']}")

    out["alerts"] = bad
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"last {args.hours}h — {len(rows)} (lane, model) groups")
        for r in out["lanes"]:
            print(
                f"  {r['lane']:14s} {r['model']:38s} "
                f"n={r['calls']:5d} tok={r['tokens']:>10d} "
                f"${r['cost_usd']:.4f} ${r['usd_per_mtok']}/Mtok "
                f"cache={r['cache_hit_ratio']} empty={r['empty_rate']} "
                f"err={r['error_rate']}"
            )
        if bad:
            print("ALERTS: " + "; ".join(bad))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
