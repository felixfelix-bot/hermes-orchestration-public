#!/usr/bin/env python3
"""cache_routing_ab — shadow replay of legacy vs cache-aware router pricing.

Reads recent api_calls sessions and compares the static-0.91 price vs the
session-observed cache-ratio price on each lane/model rate row. Prints JSON
with session count, switch count, and estimated blended-rate delta.
"""
from __future__ import annotations
import argparse, json, os, sqlite3, sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "engine"))
sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))
import flat_router as fr  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.expanduser("~/.hermes/bot/zai_usage.db"))
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--min-prompt", type=int, default=20000)
    ap.add_argument("--limit", type=int, default=200)
    args = ap.parse_args(argv)
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT session_id, key_name, model, COUNT(*), SUM(prompt_tokens), SUM(cached_tokens) "
        "FROM api_calls WHERE ts>? AND prompt_tokens>=? AND session_id IS NOT NULL "
        "GROUP BY session_id, key_name, model ORDER BY SUM(prompt_tokens) DESC LIMIT ?",
        (__import__("time").time() - args.hours * 3600, args.min_prompt, args.limit)).fetchall()
    con.close()
    sessions = {}
    for sid, lane, model, n, pt, ct in rows:
        if not sid: continue
        total = pt or 0; cached = ct or 0
        ratio = max(0.0, min(1.0, cached / total)) if total else 0.0
        rec = sessions.setdefault(sid, {"prompt": 0, "cached": 0, "lanes": {}})
        rec["prompt"] += total; rec["cached"] += cached
        rec["lanes"][lane] = rec["lanes"].get(lane, 0) + 1
    out = {"sessions": len(sessions), "sessions_with_cache": 0, "legacy_cost": 0.0,
           "cache_aware_cost": 0.0, "estimated_delta": 0.0, "switch_candidates": 0,
           "samples": []}
    for sid, rec in sessions.items():
        ratio = (rec["cached"] / rec["prompt"]) if rec["prompt"] else 0.0
        if ratio <= 0.05: continue
        out["sessions_with_cache"] += 1
        row = fr._model_rate_row(next(iter(rec["lanes"])), "deepseek/deepseek-flash")
        if not isinstance(row, dict): continue
        legacy = fr._blend_model_rate(row) or 0.0
        aware = fr._blend_model_rate(row, cache_ratio=ratio) or 0.0
        out["legacy_cost"] += legacy; out["cache_aware_cost"] += aware
        # A switch is flagged when the cache-aware blended rate differs by >15%
        # (same hysteresis band used by select_provider).
        if legacy > 0 and abs(aware - legacy) / legacy > 0.15:
            out["switch_candidates"] += 1
        if len(out["samples"]) < 10:
            out["samples"].append({"session": sid[:12], "ratio": round(ratio, 3),
                                   "legacy_blend": round(legacy, 5),
                                   "cache_aware_blend": round(aware, 5)})
    if out["sessions_with_cache"]:
        out["estimated_delta"] = round(out["cache_aware_cost"] - out["legacy_cost"], 5)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
