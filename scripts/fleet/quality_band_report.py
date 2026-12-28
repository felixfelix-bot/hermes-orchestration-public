#!/usr/bin/env python3
"""quality_band_report — distribution + Kev fallback/rejection summary.

Reads the ready cards, the quality-band applied state and kev_routing.jsonl.
It never writes. Use it after a Kev/assign pass to see where the policy landed.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from collections import Counter
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
BOARDS = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
ROUTING = BOT / "kev_routing.jsonl"
APPLIED = BOT / "quality_band_applied.json"
KEV_STATE = BOT / "kev_applied_models.json"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _boards() -> list[str]:
    try:
        return [str(b) for b in (json.loads(POLICY.read_text()).get("boards") or [])]
    except Exception:
        return []


ACTIVE_STATUSES = ("ready", "blocked", "todo", "triage", "running")


def _cards(statuses: tuple[str, ...]) -> list[dict]:
    out = []
    q = ",".join("?" for _ in statuses)
    for board in _boards():
        db = BOARDS / board / "kanban.db"
        if not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                f"SELECT id, status, model_override, priority, urgency "
                f"FROM tasks WHERE status IN ({q})", statuses).fetchall()
            con.close()
            for r in rows:
                d = dict(r)
                d["board"] = board
                out.append(d)
        except Exception:
            continue
    return out


def _ready() -> list[dict]:
    return _cards(("ready",))


def _active() -> list[dict]:
    return _cards(ACTIVE_STATUSES)


def _kev_recent(limit: int = 500) -> list[dict]:
    if not ROUTING.exists():
        return []
    rows = []
    for line in ROUTING.read_text().splitlines()[-limit:]:
        try:
            d = json.loads(line)
        except Exception:
            continue
        if d.get("kind") in ("model", "apply"):
            rows.append(d)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--limit", type=int, default=500)
    args = ap.parse_args()

    applied = _read(APPLIED, {})
    kev_state = _read(KEV_STATE, {})
    ready = _ready()
    active = _active()
    models = Counter(r.get("model_override") or "(none)" for r in ready)
    recent = _kev_recent(args.limit)
    decisions = [r for r in recent if r.get("kind") == "model"]
    fallback = Counter(r.get("fallback_reason") or "none" for r in decisions)
    known = [r for r in decisions if r.get("decision_source")]
    legacy = len(decisions) - len(known)
    sources = Counter(r.get("decision_source") for r in known)
    cache_hits = sum(1 for r in known if r.get("cache_hit"))
    kev_band = {(r.get("board"), r.get("task_id")): r.get("band")
                for r in decisions if r.get("band")}
    bands = Counter(
        (applied.get(f"{r['board']}/{r['id']}") or {}).get("band")
        or kev_band.get((r["board"], r["id"]))
        or "(manual/unknown)"
        for r in ready)

    out = {
        "ready_total": len(ready),
        "models": dict(models),
        "bands": dict(bands),
        "kev_decisions": len(decisions),
        "kev_fallback": dict(fallback),
        "decision_sources": dict(sources),
        "cache_hits": cache_hits,
        "cache_hit_rate": (round(cache_hits / len(known), 4)
                           if known else None),
        "legacy_decisions": legacy,
        "active_total": len(active),
        "active_models": dict(Counter(r.get("model_override") or "(none)"
                                      for r in active)),
        "manual_pins": sum(1 for r in active
                           if r.get("model_override")
                           and f"{r['board']}/{r['id']}" not in applied
                           and f"{r['board']}/{r['id']}" not in kev_state),
        "policy_owned": sum(1 for r in active
                            if f"{r['board']}/{r['id']}" in applied
                            or f"{r['board']}/{r['id']}" in kev_state),
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"ready cards: {out['ready_total']}  active: {out['active_total']}")
        print("models:", out["models"])
        print("bands: ", out["bands"])
        print(f"Kev decisions: {out['kev_decisions']}  fallback: {out['kev_fallback']}")
        print(f"decision sources: {out['decision_sources']}  "
              f"cache hit rate: {out['cache_hit_rate']}")
        print(f"active manual pins: {out['manual_pins']}  "
              f"policy-owned: {out['policy_owned']}  "
              f"active models: {out['active_models']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
