#!/usr/bin/env python3
"""openwrt_build_guard.py — keep OpenWrt SDK builds off metered/LAN hosts (Phase V2).

A build that pulls `openwrt/sdk:*`, SDK `dl/` artifacts, or any OpenWrt image
must run on the build VPSes (node-c, node-d), never on a local LAN host
whose gateway cap is metered. This is the decision function + CLI that a worker
(or a wrapper) calls before building; it never builds anything itself.

Policy (state/fleet/openwrt_lab.json -> ~/.hermes/bot/openwrt_lab.json):
  "build_hosts": ["node-c", "node-d"],
  "lan_hosts": ["node-a", "node-b", "node-e", "node-f"],
  "allow_local_internet_fetch": false

Usage:
  openwrt_build_guard.py --host node-a           # exit 2 (offload required)
  openwrt_build_guard.py --host node-c        # exit 0
  openwrt_build_guard.py --host node-a --no-fetch  # exit 0 (no network)
  openwrt_build_guard.py --host node-a --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
POLICY = HERMES / "bot" / "openwrt_lab.json"

DEFAULT_POLICY = {
    "build_hosts": ["node-c", "node-d"],
    "lan_hosts": ["node-a", "node-b", "node-e", "node-f"],
    "allow_local_internet_fetch": False,
}


def load_policy(path: Path | None = None) -> dict:
    pol = dict(DEFAULT_POLICY)
    try:
        pol.update(json.loads((path or POLICY).read_text()))
    except Exception:
        pass
    pol["build_hosts"] = list(pol.get("build_hosts") or DEFAULT_POLICY["build_hosts"])
    pol["lan_hosts"] = list(pol.get("lan_hosts") or DEFAULT_POLICY["lan_hosts"])
    return pol


def decide(host: str, policy: dict, local_fetch: bool = True) -> dict:
    """Return {action: allow|offload, reason, build_host}.

    `local_fetch=False` means the build does no network I/O, so it is safe
    anywhere. Otherwise a build is only allowed on a configured build host, or
    (opt-in) on a non-LAN host when `allow_local_internet_fetch` is true.
    """
    build_hosts = policy.get("build_hosts") or []
    lan_hosts = policy.get("lan_hosts") or []
    target = build_hosts[0] if build_hosts else ""
    if host in build_hosts:
        return {"action": "allow", "reason": "build host", "build_host": host}
    if not local_fetch:
        return {"action": "allow", "reason": "no network fetch", "build_host": host}
    if host in lan_hosts:
        return {"action": "offload", "reason": "metered LAN host", "build_host": target}
    if policy.get("allow_local_internet_fetch"):
        return {"action": "allow", "reason": "local fetch allowed by policy", "build_host": host}
    return {"action": "offload", "reason": "not a build host", "build_host": target}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="OpenWrt build placement guard (Phase V2)")
    ap.add_argument("--host", default=os.environ.get("FLEET_NODE", ""))
    ap.add_argument("--config", default=str(POLICY))
    ap.add_argument("--no-fetch", action="store_true",
                    help="the build does no network I/O (safe anywhere)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    pol = load_policy(Path(args.config))
    d = decide(args.host, pol, local_fetch=not args.no_fetch)
    d["host"] = args.host
    if args.json:
        print(json.dumps(d))
    else:
        print(f"{d['action']}: host={args.host or '?'} reason={d['reason']} "
              f"build_host={d['build_host']}")
    return 0 if d["action"] == "allow" else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
