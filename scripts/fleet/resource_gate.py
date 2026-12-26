#!/usr/bin/env python3
"""resource_gate.py — decide whether/where the two-node Hermes fleet can dispatch.

Reads the local heartbeat (~/.hermes/bot/fleet_heartbeat.json) and peer
heartbeats (~/.hermes/bot/peers/*.json), plus thresholds in
~/.hermes/bot/fleet.json ("caps"). Never spawns anything; pure decision logic.

See docs/PLAN-fleet-dispatch.md (D-121).

Usage:
  resource_gate.py                    # exit 0 if ANY node is dispatchable
  resource_gate.py --node node-b        # exit 0 if node-b is dispatchable
  resource_gate.py --pick             # print the best node name, or nothing
  resource_gate.py --json             # full decision as JSON

Config (~/.hermes/bot/fleet.json) example:
{
  "node": "node-b", "role": "stable",
  "peers": [{"name": "node-a", "host": "192.0.2.2.43", "user": "fleet",
             "key": "~/.ssh/laptop_sync"}],
  "caps": {
    "stale_after_s": 120,
    "max_load_per_cpu": 0.8,
    "min_mem_available_mb": 2560,
    "min_disk_free_gb": 15,
    "max_workers": {"node-b": 6, "node-a": 6}
  }
}
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HOME = Path.home()
BOT = HOME / ".hermes" / "bot"

DEFAULT_CAPS = {
    "stale_after_s": 120,
    "max_load_per_cpu": 0.8,
    "min_mem_available_mb": 2560,
    "min_disk_free_gb": 15,
    # Hold NEW dispatch before the filesystem can no longer create files.
    # 2026-10-06 node-g exhausted inodes at 69% disk; disk caps alone missed it.
    "max_inode_used_pct": 95.0,
    "max_workers": {},
}


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default if default is not None else {}


def load() -> tuple[dict, list[dict]]:
    caps = dict(DEFAULT_CAPS)
    caps.update(_read_json(BOT / "fleet.json", {}).get("caps", {}) or {})
    beats: list[dict] = []
    local = _read_json(BOT / "fleet_heartbeat.json", None)
    if local:
        beats.append(local)
    for f in sorted((BOT / "peers").glob("*.json")):
        beat = _read_json(f, None)
        if beat:
            beats.append(beat)
    return caps, beats


def evaluate(beat: dict, caps: dict, now: int) -> dict:
    import time

    node = beat.get("node", "?")
    max_workers = (caps.get("max_workers") or {}).get(node)
    if max_workers is None:
        max_workers = 6
    pressure = beat.get("pressure") or {}
    smoothed = pressure.get("smoothed_cap")
    effective_cap = smoothed if isinstance(smoothed, int) else max_workers
    reasons: list[str] = []
    age = now - int(beat.get("ts", 0))
    if age > caps["stale_after_s"]:
        reasons.append(f"stale heartbeat ({age}s)")
    if beat.get("load1_per_cpu", 0) >= caps["max_load_per_cpu"]:
        reasons.append(f"load {beat.get('load1')} ({beat.get('load1_per_cpu')}/cpu)")
    if beat.get("mem_available_mb", 0) < caps["min_mem_available_mb"]:
        reasons.append(f"mem_avail {beat.get('mem_available_mb')}MB")
    if beat.get("disk_free_gb", 0) < caps["min_disk_free_gb"]:
        reasons.append(f"disk {beat.get('disk_free_gb')}GB")
    if beat.get("inode_used_pct", 0) >= caps.get("max_inode_used_pct", 95.0):
        reasons.append(f"inodes {beat.get('inode_used_pct')}%")
    if beat.get("storage_ok") is False:
        # 2026-10-09: a wedged network mount under $HOME / unwritable home makes
        # the node unsuitable for work regardless of CPU/mem headroom.
        reasons.append("storage not ok (wedged/remote mount or unwritable home)")
    if effective_cap <= 0:
        reasons.append(f"pressure cap {effective_cap}")
    elif beat.get("hermes_workers", 0) >= effective_cap:
        reasons.append(f"workers {beat.get('hermes_workers')}/{effective_cap}")
    router = beat.get("router", {}) or {}
    if router.get("throttle") or router.get("quota_pause"):
        reasons.append("router throttled/quota-paused")
    return {
        "node": node,
        "role": beat.get("role"),
        "dispatchable": not reasons,
        "reasons": reasons,
        "cap": effective_cap,
        "headroom": pressure.get("min_headroom"),
        "load1_per_cpu": beat.get("load1_per_cpu"),
        "mem_available_mb": beat.get("mem_available_mb"),
        "disk_free_gb": beat.get("disk_free_gb"),
        "inode_used_pct": beat.get("inode_used_pct"),
        "storage_ok": beat.get("storage_ok"),
        "d_state_count": beat.get("d_state_count"),
        "workers": beat.get("hermes_workers"),
        "age_s": age,
    }


def decide() -> dict:
    import time

    caps, beats = load()
    now = int(time.time())
    evals = [evaluate(b, caps, now) for b in beats]
    ok = [e for e in evals if e["dispatchable"]]
    budget = sum(e["cap"] for e in ok)
    pick = max(
        ok,
        key=lambda e: ((e["headroom"] if e["headroom"] is not None else 0),
                       -(e["load1_per_cpu"] or 0)),
    )["node"] if ok else None
    return {"pick": pick, "any": bool(ok), "budget": budget, "nodes": evals}


def main(argv: list[str]) -> int:
    result = decide()
    want = None
    if "--node" in argv:
        i = argv.index("--node")
        want = argv[i + 1] if i + 1 < len(argv) else None
    if "--json" in argv:
        print(json.dumps(result, indent=1))
    elif want:
        for node in result["nodes"]:
            if node["node"] == want:
                print(f"{want}: {'OK' if node['dispatchable'] else 'BLOCKED ' + ', '.join(node['reasons'])}")
                return 0 if node["dispatchable"] else 1
        print(f"{want}: NO_HEARTBEAT")
        return 1
    elif "--pick" in argv:
        if result["pick"]:
            print(result["pick"])
        return 0 if result["pick"] else 1
    else:
        for node in result["nodes"]:
            state = "OK" if node["dispatchable"] else "BLOCKED (" + ", ".join(node["reasons"]) + ")"
            print(f"{node['node']:12s} cap={node['cap']} headroom={node['headroom']} "
                  f"load/cpu={node['load1_per_cpu']} mem={node['mem_available_mb']}MB "
                  f"disk={node['disk_free_gb']}GB inodes={node['inode_used_pct']}% "
                  f"workers={node['workers']} -> {state}")
        print(f"pick: {result['pick']}  budget: {result['budget']}")
    return 0 if result["any"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
