#!/usr/bin/env python3
"""fleet_claims_compact.py — prune duplicate/stale claims in fleet_queue_state.json
(Phase W2.7).

`fleet_queue_state.json` accumulates a per-task list of claim events; duplicates
(the same node+ts) and old entries (past a TTL) bloat it over time. This
compacts in place (atomic write + backup). Dry-run by default is NOT assumed —
pass --dry-run to inspect.

Pure `compact()` is unit-tested.

Usage:
  fleet_claims_compact.py [--state PATH] [--ttl-days 7] [--keep 5] [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_STATE = HERMES / "bot" / "fleet_queue_state.json"


def compact(claims: dict, now: float | None = None, ttl_days: float = 7,
            keep: int = 5) -> tuple[dict, dict]:
    """Dedupe by (node, ts), drop entries older than ttl, keep the newest `keep`
    per task. Returns (new_claims, stats)."""
    now = now or time.time()
    cutoff = now - ttl_days * 86400
    out: dict[str, list] = {}
    before = after = 0
    for key, events in (claims or {}).items():
        if not isinstance(events, list):
            continue
        before += len(events)
        seen = set()
        cleaned = []
        for e in events:
            if not isinstance(e, dict):
                continue
            try:
                ts = float(e.get("ts", 0))
            except (TypeError, ValueError):
                ts = 0.0
            sig = (e.get("node"), ts, e.get("headroom"))
            if sig in seen or ts < cutoff:
                continue
            seen.add(sig)
            cleaned.append(e)
        cleaned.sort(key=lambda e: float(e.get("ts", 0)))
        cleaned = cleaned[-keep:] if keep > 0 else cleaned
        if cleaned:
            out[key] = cleaned
            after += len(cleaned)
    return out, {"tasks_before": len(claims or {}), "tasks_after": len(out),
                 "events_before": before, "events_after": after,
                 "removed": before - after}


def compact_state(path: Path, ttl_days: float = 7, keep: int = 5,
                  dry_run: bool = False) -> dict:
    try:
        d = json.loads(path.read_text())
    except Exception:
        return {"error": "unreadable", "path": str(path)}
    new, stats = compact(d.get("claims", {}), ttl_days=ttl_days, keep=keep)
    stats["path"] = str(path)
    stats["dry_run"] = dry_run
    if not dry_run:
        if path.exists():
            shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
        d["claims"] = new
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(d, indent=1))
        tmp.replace(path)
    return stats


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Compact fleet claim history (W2.7)")
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--ttl-days", type=float, default=7)
    ap.add_argument("--keep", type=int, default=5)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = compact_state(Path(args.state), args.ttl_days, args.keep, args.dry_run)
    print(json.dumps(rep, indent=1) if args.json else f"claims_compact: {rep}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
