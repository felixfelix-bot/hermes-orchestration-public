#!/usr/bin/env python3
"""per_model_outcomes.py — measured per-model gate/verification pass-rate (T2).

The benchmark floors in ``model_benchmarks.yaml`` are *curated* evidence. Once
verification events carry a ``model`` column (T2, 2026-09-24), this reports our
*measured* pass rate per model so floors can be validated against real
outcomes instead of staying curated forever.

Usage:
  per_model_outcomes.py [--db PATH ...] [--glob PATTERN] [--json]
"""
from __future__ import annotations

import argparse
import glob
import json
import sqlite3
import sys
from pathlib import Path


def summarize_db(path: str) -> dict[str, dict]:
    """Per-model {total, passed, pass_rate} for one evidence DB."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(verification_events)")}
        if "model" not in cols:
            return {}
        rows = con.execute(
            "SELECT COALESCE(NULLIF(model,''),'(unknown)') AS m, COUNT(*), "
            "SUM(CASE WHEN status='passed' THEN 1 ELSE 0 END) "
            "FROM verification_events GROUP BY m").fetchall()
    finally:
        con.close()
    return {m: {"total": n, "passed": (p or 0),
                "pass_rate": ((p or 0) / n if n else 0.0)}
            for m, n, p in rows}


def aggregate(paths: list[str]) -> dict[str, dict]:
    agg: dict[str, dict] = {}
    for p in paths:
        try:
            per = summarize_db(p)
        except (sqlite3.Error, OSError):
            continue
        for m, v in per.items():
            t = agg.setdefault(m, {"total": 0, "passed": 0})
            t["total"] += v["total"]
            t["passed"] += v["passed"]
    for v in agg.values():
        v["pass_rate"] = v["passed"] / v["total"] if v["total"] else 0.0
    return agg


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", action="append", default=[])
    ap.add_argument("--glob",
                    default=str(Path.home() / ".hermes/profiles/*/verification_evidence.db"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    paths = args.db or glob.glob(args.glob)
    agg = aggregate(paths)
    if args.json:
        print(json.dumps(agg, indent=1))
        return 0
    if not agg:
        print("(no model-attributed verification events yet)")
        return 0
    print(f"{'model':34} {'total':>7} {'passed':>7} {'pass_rate':>10}")
    for m, v in sorted(agg.items(), key=lambda kv: -kv[1]["total"]):
        print(f"{m:34} {v['total']:7d} {v['passed']:7d} {v['pass_rate']*100:9.1f}%")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
