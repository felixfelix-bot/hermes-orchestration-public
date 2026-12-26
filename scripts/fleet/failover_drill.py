#!/usr/bin/env python3
"""failover_drill.py — verify deterministic singleton takeover without killing services.

ADR-012/014: every singleton (responder, router, board writer, CI, treasurer) is
elected deterministically and must fail over when its holder dies. This drills the
*decision*: take the real heartbeats, mark the current leader stale, re-resolve,
and assert a different, deterministic winner emerges — then restore.

Pure `drill()` is unit-tested; the CLI runs it against the live heartbeat set.

Usage:
  failover_drill.py [--json]   # exit 0 when takeover is verified
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import router_lease as rl  # type: ignore


def drill(heartbeats: dict, now: int, stale: int = rl.STALE_AFTER_S) -> dict:
    """Simulate the leader's death and re-resolve. Returns a verdict dict."""
    first = rl.resolve(heartbeats, now, stale)
    if not first or len(heartbeats) < 2:
        return {"ok": False, "reason": "need >=2 live nodes to drill",
                "leader": first, "successor": None}
    # stale the winner's heartbeat, keep the rest alive
    simulated = {n: (dict(hb) if n != first else {**hb, "ts": 0})
                 for n, hb in heartbeats.items()}
    successor = rl.resolve(simulated, now, stale)
    ok = successor is not None and successor != first
    return {"ok": ok, "leader": first, "successor": successor,
            "reason": "takeover verified" if ok else "no successor emerged"}


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    hb = rl.load_heartbeats()
    now = int(__import__("time").time())
    v = drill(hb, now)
    print(json.dumps(v, indent=2) if args.json else
          f"failover drill: {'PASS' if v['ok'] else 'SKIP/FAIL'} — "
          f"leader={v['leader']} successor={v['successor']} ({v['reason']})")
    return 0 if v["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
