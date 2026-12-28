#!/usr/bin/env python3
"""fleet_root.py — the Hermes-root election (Phase U).

Mirrors FIPS's root rule — *lexicographically-smallest node id among reachable
nodes* — but over **Hermes** node ids only, so it is independent of the FIPS
transport root (a non-Hermes peer like `andre` is excluded by set membership).

`hermes_node_id = SHA-256(x-only ops pubkey)[:16]` (see hermes_node_id.py), and
`hermes_root = min(hermes_node_id)` among heartbeats fresh within STALE_S.

Usage:
  fleet_root.py status [--json]     # my id, root node/id, is_root
  fleet_root.py resolve [--json]    # just the root node id
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
LOCAL_HB = BOT / "fleet_heartbeat.json"
PEERS = BOT / "peers"
ROUTER_JSON = BOT / "router.json"
# Leader pin (config-as-code): the shared proxy must serve from the node that
# holds the LLM credential + recorded data, not the lexicographic min node id.
PIN_ENV = "FLEET_ROOT_PIN"
STALE_S = int(os.environ.get("FLEET_ROOT_STALE_S", "180"))
# Heartbeat pushes are sequential and can take up to ~60s (PUSH_BUDGET_S), so a
# 30s window marked every real heartbeat stale. 180s covers one slow push plus
# one missed timer tick; the direct router probe (WS1) is the fast failure path.
# Peer heartbeat files only; fleet_health.py writes peers/<n>.health.json and the
# ownership ledger peers/<n>.ownership.json — different schemas, skip them.
_SKIP_SUFFIXES = (".health.json", ".ownership.json")
# Root worker policy (Phase U4): the root is the LLM server, so it reserves
# headroom. Dispatch none while >=2 fresh peers exist (fresh_nodes >= 3 counting
# self); keep 1 when it is the only fresh node so a lone root still progresses.
ROOT_FRESH_PEERS_MIN = 3


def _read_json(p: Path, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def load_heartbeats() -> dict[str, dict]:
    out: dict[str, dict] = {}
    local = _read_json(LOCAL_HB, {})
    if isinstance(local, dict) and local.get("node"):
        out[str(local["node"])] = local
    if PEERS.is_dir():
        for f in sorted(PEERS.glob("*.json")):
            if f.name.endswith(_SKIP_SUFFIXES):
                continue
            hb = _read_json(f, {})
            if isinstance(hb, dict) and hb.get("node"):
                out[str(hb["node"])] = hb
    return out


def _fresh(hb: dict, now: int, stale: int = STALE_S) -> bool:
    try:
        return (now - int(hb.get("ts", 0))) <= stale
    except (TypeError, ValueError):
        return False


def elect(heartbeats: dict[str, dict], now: int | None = None,
          stale: int = STALE_S, pin: str | None = None) -> tuple[str, str] | None:
    """Return (node, hermes_node_id) with the smallest fresh hermes_node_id.

    When `pin` names a node, the pin is AUTHORITATIVE: the result is that node
    (using its heartbeat even if stale, so a follower can still read its FIPS
    address) or None — never another node. Without this, a stale leader heartbeat
    lets a follower elect ITSELF and start serving the shared proxy, breaking the
    single-active design (2026-10-12: node-f self-elected as root while node-a's
    heartbeat was stale, started its own proxy + share, and fought the forward).
    """
    now = int(now if now is not None else time.time())
    if pin:
        hb = heartbeats.get(str(pin))
        if not isinstance(hb, dict):
            return None
        nid = str(hb.get("hermes_node_id") or "")
        return (nid, str(pin)) if len(nid) == 32 else None
    cand = []
    for node, hb in heartbeats.items():
        if not isinstance(hb, dict) or not _fresh(hb, now, stale):
            continue
        nid = str(hb.get("hermes_node_id") or "")
        if len(nid) == 32:
            cand.append((nid, node))
    return min(cand) if cand else None


def load_override(ttl_s: float = 600.0, now: float | None = None) -> str | None:
    """Fresh failover override written by root_watch (WS2B), else None."""
    data = _read_json(BOT / "router_leader.json", {})
    if not isinstance(data, dict) or not data.get("leader"):
        return None
    try:
        ts = float(data.get("ts") or 0)
        age = (now if now is not None else time.time()) - ts
    except (TypeError, ValueError):
        return None
    if age < 0 or age > ttl_s:
        return None
    return str(data["leader"])


def load_pin(router_json: str | os.PathLike | None = None) -> str | None:
    """Resolve the leader pin: env > fresh failover override > router.json.

    The override is written only by root_watch when the pin has been down past
    the failover threshold and a warm, credentialed standby was promoted. It
    expires, so a stale override cannot pin the fleet indefinitely.
    """
    env = os.environ.get(PIN_ENV)
    if env:
        return str(env)
    override = load_override()
    if override:
        return override
    # resolve at call time (see live fix) so repointing BOT is isolated
    p = Path(router_json) if router_json is not None else (BOT / "router.json")
    data = _read_json(p, {})
    if isinstance(data, dict):
        val = data.get("active") or data.get("leader_pin")
        if val:
            return str(val)
    # Placement registry fallback (config-as-code): a node seeded from
    # placement.json but not yet router.json still pins the shared router.
    placement = _read_json(BOT / "placement.json", {})
    if not isinstance(placement, dict):
        placement = _read_json(
            Path(__file__).resolve().parents[2] / "state" / "fleet" / "placement.json",
            {},
        )
    if isinstance(placement, dict):
        active = ((placement.get("singletons") or {}).get("shared-router") or {}).get(
            "active"
        )
        if active:
            return str(active)
    return None


def effective_cap(is_root: bool, fresh_nodes: int, static_cap: int,
                  root_offload_max: int = 0, lone_root_cap: int = 1) -> int:
    """Root-aware dispatched-worker cap (Phase U4).

    Non-root: unchanged `static_cap`. Root: reserve headroom for LLM traffic —
    `root_offload_max` (default 0) once >=2 fresh peers exist, else `lone_root_cap`
    so a lone/loaded root still makes progress. Never exceeds `static_cap`.
    """
    if not is_root:
        return static_cap
    target = root_offload_max if fresh_nodes >= ROOT_FRESH_PEERS_MIN else lone_root_cap
    return max(0, min(target, static_cap))


def status(now: int | None = None, pin: str | None = None) -> dict:
    hbs = load_heartbeats()
    local = _read_json(LOCAL_HB, {})
    my_node = local.get("node") or os.environ.get("FLEET_NODE", "")
    my_id = str(local.get("hermes_node_id") or "")
    pin = pin if pin is not None else load_pin()
    # The pin is authoritative for the pinned node ITSELF: the leader must serve
    # even when its own heartbeat is stale/absent (which otherwise drops it from
    # the fresh set and hands the root to another node — observed 2026-10-12
    # when enabling root-watch on node-a demoted it to a follower of node-e and
    # killed the fleet's shared proxy).
    local_names = {str(my_node), str(local.get("hostname") or "")}
    if pin and str(pin) in local_names:
        return {"my_node": my_node, "my_id": my_id, "root_node": str(pin),
                "root_id": my_id, "is_root": True, "fresh_count": 0,
                "fresh_nodes": [], "pinned": True}
    root = elect(hbs, now, pin=pin)
    root_node, root_id = (root[1], root[0]) if root else (None, None)
    t = int(now if now is not None else time.time())
    fresh = sorted(n for n, hb in hbs.items() if _fresh(hb, t))
    return {"my_node": my_node, "my_id": my_id, "root_node": root_node,
            "root_id": root_id, "is_root": bool(my_id and my_id == root_id),
            "fresh_count": len(fresh), "fresh_nodes": fresh}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Hermes-root election (Phase U)")
    ap.add_argument("cmd", choices=["status", "resolve"])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    st = status()
    if args.cmd == "resolve":
        print(st["root_node"] or "")
    elif args.json:
        print(json.dumps(st, indent=1))
    else:
        print(f"root={st['root_node']} is_root={st['is_root']} my_id={st['my_id']} "
              f"fresh={st['fresh_nodes']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(argv=__import__("sys").argv[1:]))
