#!/usr/bin/env python3
"""fleet_status.py — fleet capacity + work-pool status for agents/operators (K.6).

Human or --json view of every node's headroom_score, role, fit, and the current
fleet queue, plus a routing recommendation. This is the CLI the `fleet-status`
skill tells agents to call, and it doubles as an MCP tool backend.

Usage:
  fleet_status.py [--json] [--recommend]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fleet_bot_dir import is_capacity_telemetry, resolve_bot  # noqa: E402
from fleet_bot_dir import coerce_finite  # noqa: E402

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))

# Resolution policy lives in ONE place (fleet_bot_dir.py) — the cold review of
# PR #451 (F3) flagged the previous private _resolve_bot/_has_state duplicate
# for drifting from the predicate collect() actually applies. The shared
# module derives the fallback root from HERMES_HOME (never assuming $HOME,
# F1) and only accepts usable capacity telemetry as "state" (F2).
BOT = resolve_bot(HERMES)


def _resolve_bot(hermes: Path) -> Path:
    """Backcompat shim: delegates to the ONE shared resolver (fleet_bot_dir).

    Kept so existing callers/tests of ``fleet_status._resolve_bot`` keep
    working; the policy itself lives only in fleet_bot_dir.py (F3).
    """
    return resolve_bot(hermes)


def _read(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return d


def collect() -> dict:
    cfg = _read(BOT / "fleet.json", {})
    me = cfg.get("node") or socket.gethostname()
    nodes = []
    local = _read(BOT / "fleet_health.json", None)
    if is_capacity_telemetry(local):
        nodes.append(local)
    for f in sorted((BOT / "peers").glob("*.json")):
        h = _read(f, None)
        # ONE shared predicate (fleet_bot_dir.is_capacity_telemetry, F3):
        # accepts BOTH telemetry producers — fleet_health.py's rich
        # <node>.health.json (headroom_score) AND fleet_heartbeat.py's
        # <node>.json capacity payload (load1_per_cpu) — while rejecting
        # unrelated JSON, exactly matching what the resolver counts as
        # capacity state (F2).
        if is_capacity_telemetry(h):
            nodes.append(h)
    by = {}
    for n in nodes:
        nm = n.get("node")
        if nm:
            by[nm] = n
    nodes = list(by.values())
    now = time.time()
    out_nodes = []
    for n in nodes:
        # Sanitise on the way out too: a record can pass the (finite-numeric)
        # predicate on ONE signal while carrying a malformed value in another
        # field. Coerce here so the gating path (float()/max() comparisons)
        # can never raise on crafted JSON (F2, cold review #455).
        hs = coerce_finite(n.get("headroom_score"))
        load = coerce_finite(n.get("load1_per_cpu"))
        if hs is None and load is not None:
            # capacity-only heartbeat: derive a coarse headroom so routing can
            # still prefer an idle node over the self (health) node.
            hs = round(max(0.0, 1.0 - load), 2)
        ts = coerce_finite(n.get("ts"))
        out_nodes.append({
            "node": n.get("node"),
            "role": n.get("role"),
            "headroom_score": hs,
            "workers": n.get("hermes_workers"),
            "fleet_cap": n.get("fleet_cap") or n.get("static_cap_effective"),
            "load1_per_cpu": load,
            "mem_available_mb": n.get("mem_available_mb"),
            "waste_ratio": n.get("waste_ratio"),
            "age_s": int(now - (ts or 0)),
            "max_class": (n.get("fit") or {}).get("max_class"),
            "exclusions": (n.get("fit") or {}).get("exclusions"),
            "repos": len((n.get("fit") or {}).get("repos", [])),
        })
    best = max((n for n in out_nodes if n["age_s"] < 300),
               key=lambda n: (n.get("headroom_score") or 0), default=None)
    state = _read(BOT / "fleet_queue_state.json", {"tasks": {}})
    return {"self": me, "nodes": out_nodes, "best_node": best["node"] if best else None,
            "queue_size": len(state.get("tasks", {}))}


def recommend(d: dict) -> str:
    b = next((n for n in d["nodes"] if n["node"] == d["best_node"]), None)
    if not b:
        return "No node has fresh capacity data."
    return (f"Route resource-intensive (heavy) work to {b['node']} "
            f"(headroom_score={b['headroom_score']}, repos={b['repos']}). "
            f"Keep experiments/canary-only and local-key tasks on their origin node. "
            f"Fleet queue depth: {d['queue_size']}.")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--recommend", action="store_true")
    args = ap.parse_args(argv)
    d = collect()
    if args.json:
        print(json.dumps(d, indent=1))
        return 0
    print(f"Fleet status (self={d['self']})")
    for n in sorted(d["nodes"], key=lambda x: -(x.get("headroom_score") or 0)):
        print(f"  {n['node']:9} role={n['role']:7} headroom={n['headroom_score']} "
              f"workers={n['workers']}/{n['fleet_cap']} load/cpu={n['load1_per_cpu']} "
              f"waste={n['waste_ratio']} repos={n['repos']} "
              f"excl={n['exclusions']} age={n['age_s']}s")
    print(f"  best headroom: {d['best_node']}   queue={d['queue_size']}")
    if args.recommend:
        print("  recommend: " + recommend(d))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
