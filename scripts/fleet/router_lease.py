#!/usr/bin/env python3
"""router_lease.py — deterministic election for the shared flat router (ADR-014).

The shared router has exactly one active holder, chosen deterministically from
the fleet heartbeats so every node agrees without a coordinator. Rule: among
non-stale heartbeats, the **lexicographically smallest node id** wins. (A
file-replication + `--apply` reconcile keeps a *stable* local endpoint:
the winner runs the shared proxy on the NetBird IP; every other node runs a
local socat forward 127.0.0.1:9099 -> winner:9099, so `model.base_url` never
changes on failover.)

Commands:
  router_lease.py resolve [--json]     # print the winner (no side effects)
  router_lease.py status               # local node + current leader
  router_lease.py apply [--dry-run]    # resolve + reconcile services on this node
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
PEERS = BOT / "peers"
LEADER_FILE = BOT / "router_leader.json"
LOCAL_HB = BOT / "fleet_heartbeat.json"
STALE_AFTER_S = int(os.environ.get("ROUTER_LEASE_STALE_S", "120"))
SHARED_PORT = int(os.environ.get("ROUTER_SHARED_PORT", "9099"))


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def load_heartbeats() -> dict[str, dict]:
    """Return {node: heartbeat} for the local node and all peers."""
    out: dict[str, dict] = {}
    local = _read_json(LOCAL_HB, {})
    if isinstance(local, dict) and local.get("node"):
        out[str(local["node"])] = local
    if PEERS.is_dir():
        for f in sorted(PEERS.glob("*.json")):
            hb = _read_json(f, {})
            if isinstance(hb, dict) and hb.get("node"):
                out[str(hb["node"])] = hb
    return out


def _fresh(hb: dict, now: int, stale: int = STALE_AFTER_S) -> bool:
    try:
        return (now - int(hb.get("ts", 0))) <= stale
    except (TypeError, ValueError):
        return False


def resolve(heartbeats: dict[str, dict], now: int | None = None,
            stale: int = STALE_AFTER_S) -> str | None:
    """Deterministic winner: smallest node id among non-stale heartbeats."""
    now = int(now if now is not None else time.time())
    alive = sorted(n for n, hb in heartbeats.items()
                   if isinstance(hb, dict) and _fresh(hb, now, stale))
    return alive[0] if alive else None


def local_node() -> str:
    hb = _read_json(LOCAL_HB, {})
    return str(hb.get("node") or os.environ.get("FLEET_NODE", ""))


def _systemctl(action: str, unit: str, dry: bool) -> None:
    cmd = ["systemctl", "--user", action, unit]
    if dry:
        print("DRY:", " ".join(cmd))
        return
    subprocess.run(cmd, check=False, capture_output=True)


def apply(dry: bool = False) -> int:
    node = local_node()
    leader = resolve(load_heartbeats())
    if not leader:
        print("router_lease: no live heartbeats; leaving services as-is")
        return 0
    if not dry:
        LEADER_FILE.write_text(json.dumps(
            {"leader": leader, "ts": int(time.time()), "node": node}))
    print(f"router_lease: leader={leader} node={node} "
          f"role={'active' if leader == node else 'standby'}")
    if leader == node:
        _systemctl("start", "zai-proxy-shared.service", dry)
        _systemctl("stop", "router-forward.service", dry)
    else:
        _systemctl("stop", "zai-proxy-shared.service", dry)
        # point the local forwarder at the winner
        env = Path(os.path.expanduser("~/.config/router-forward.env"))
        if not dry:
            env.parent.mkdir(parents=True, exist_ok=True)
            env.write_text(f"ROUTER_LEADER={leader}\nROUTER_PORT={SHARED_PORT}\n")
        _systemctl("restart", "router-forward.service", dry)
    return 0


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve")
    r.add_argument("--json", action="store_true")
    sub.add_parser("status")
    a = sub.add_parser("apply")
    a.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "resolve":
        leader = resolve(load_heartbeats())
        print(json.dumps({"leader": leader}) if args.json else (leader or ""))
        return 0
    if args.cmd == "status":
        print(json.dumps({"node": local_node(),
                          "leader": resolve(load_heartbeats()),
                          "heartbeats": sorted(load_heartbeats())}, indent=2))
        return 0
    if args.cmd == "apply":
        return apply(dry=args.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
