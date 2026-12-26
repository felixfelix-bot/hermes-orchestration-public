#!/usr/bin/env python3
"""Quantify the fixed per-turn prompt overhead and the savings from the
fleet-wide prompt-budget reduction (plan 2026-10-07).

Overhead per fresh turn = system_prompt + skills_index + tool-schema JSON
(approx 4 chars/token). Usage comes from hermes-bot/zai_usage.db (api_calls).

Usage:
  python3 scripts/fleet/context_budget_report.py \
      --usage-db ~/hermes-bot/zai_usage.db \
      --profiles manager,worker-base \
      --window-days 7 --reduce-pct 40 [--json]

`--profiles` runs `hermes -p <p> prompt-size --json`; alternatively pass
`--prompt-json <file>` (a saved prompt-size output).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import time

CHARS_PER_TOKEN = 4


def fixed_overhead_tokens(prompt_json: dict) -> dict:
    """Fixed per-turn overhead in tokens.

    The system prompt ALREADY contains the skills index, memory and user
    profile — they are tiers *inside* it (see hermes_cli/prompt_size.py: the
    ``skills_index`` block is extracted FROM the volatile tier). The fixed
    per-call payload is therefore ``system_prompt`` + tool-schema JSON.
    ``skills_index`` is reported as a non-additive subset, never summed again.
    """
    sp = int(prompt_json.get("system_prompt", {}).get("chars", 0) or 0)
    tj = int(prompt_json.get("tools", {}).get("json_bytes", 0) or 0)
    sk = int(prompt_json.get("skills_index", {}).get("chars", 0) or 0)
    return {
        "system_prompt": sp / CHARS_PER_TOKEN,   # includes skills index/memory/profile
        "skills_index": sk / CHARS_PER_TOKEN,    # subset of system_prompt
        "tools": tj / CHARS_PER_TOKEN,
        "total": (sp + tj) / CHARS_PER_TOKEN,
    }


def usage_window(db_path: str, days: float, now: float | None = None,
                 model: str | None = None) -> dict:
    """Counts + token sums for api_calls newer than ``days`` days.

    The DB stopped receiving fresh rows in 2026-08; use a large ``days`` (or
    ``--model``) to cover the recorded span. ``model`` filters the model."""
    now = time.time() if now is None else now
    since = now - days * 86400
    sql = ("select count(*), coalesce(sum(prompt_tokens),0), "
           "coalesce(sum(completion_tokens),0), coalesce(sum(total_tokens),0) "
           "from api_calls where ts > ?")
    params: list = [since]
    if model:
        sql += " and model = ?"
        params.append(model)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = con.execute(sql, params).fetchone()
    finally:
        con.close()
    calls, pt, ct, tt = (int(row[0]), int(row[1]), int(row[2]), int(row[3]))
    return {
        "calls": calls,
        "prompt_tokens": pt,
        "completion_tokens": ct,
        "total_tokens": tt,
        "avg_prompt_tokens": (pt / calls) if calls else 0.0,
    }


def prompt_size_for(profile: str) -> dict:
    out = subprocess.run(
        ["hermes", "-p", profile, "prompt-size", "--json"],
        capture_output=True, text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(f"prompt-size {profile} failed: {out.stderr[:200]}")
    return json.loads(out.stdout)


def build_report(profiles: list[str], usage: dict, reduce_pct: float,
                 prompt_jsons: dict | None = None) -> dict:
    prompt_jsons = prompt_jsons or {}
    per_profile = {}
    for p in profiles:
        js = prompt_jsons.get(p)
        if js is None:
            js = prompt_size_for(p)
        per_profile[p] = fixed_overhead_tokens(js)
    overhead = {
        k: sum(v[k] for v in per_profile.values()) / len(per_profile)
        for k in ("system_prompt", "skills_index", "tools", "total")
    } if per_profile else {"system_prompt": 0, "skills_index": 0, "tools": 0, "total": 0}
    save_tokens = overhead["total"] * (reduce_pct / 100.0) * usage["calls"]
    share = (overhead["total"] / usage["avg_prompt_tokens"]) if usage["avg_prompt_tokens"] else 0.0
    return {
        "profiles": profiles,
        "avg_fixed_overhead_tokens": overhead,
        "usage": usage,
        "overhead_share_of_avg_prompt": share,
        "reduce_pct": reduce_pct,
        "projected_saved_prompt_tokens": save_tokens,
    }


def _print_human(rep: dict) -> None:
    o = rep["avg_fixed_overhead_tokens"]
    u = rep["usage"]
    print("Fixed per-turn prompt overhead (avg over profiles)")
    print(f"  system_prompt (incl. skills/memory/profile): {o['system_prompt']:,.0f} tok")
    print(f"    of which skills index (subset)           : {o['skills_index']:,.0f} tok")
    print(f"  tools schema                               : {o['tools']:,.0f} tok")
    print(f"  TOTAL (system_prompt + tools)              : {o['total']:,.0f} tok/turn")
    print()
    print(f"Usage window: {u['calls']:,} calls, {u['prompt_tokens']:,} prompt tok "
          f"({u['avg_prompt_tokens']:,.0f}/call), {u['total_tokens']:,} total tok")
    print(f"Overhead share of avg prompt: {rep['overhead_share_of_avg_prompt']*100:.1f}%")
    print(f"Projected saving at {rep['reduce_pct']:.0f}% overhead cut: "
          f"{rep['projected_saved_prompt_tokens']:,.0f} prompt tokens")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--usage-db", default="~/hermes-bot/zai_usage.db")
    ap.add_argument("--profiles", default="manager,worker-base")
    ap.add_argument("--prompt-json", help="saved prompt-size JSON (single profile)")
    ap.add_argument("--window-days", type=float, default=7.0)
    ap.add_argument("--model", help="only count this model (e.g. glm-5.2)")
    ap.add_argument("--reduce-pct", type=float, default=40.0)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    profiles = [p.strip() for p in a.profiles.split(",") if p.strip()]
    prompt_jsons = {}
    if a.prompt_json:
        prompt_jsons[profiles[0]] = json.load(open(a.prompt_json))
    import os
    usage = usage_window(os.path.expanduser(a.usage_db), a.window_days, model=a.model)
    rep = build_report(profiles, usage, a.reduce_pct, prompt_jsons)
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        _print_human(rep)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
