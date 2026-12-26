#!/usr/bin/env python3
"""net_priority_netplan.py — render a systemd-networkd/netplan fragment for the
net-priority policy (2026-10-13).

Primary NICs (allowlist) carry the default (low route-metric); secondary NICs
(e.g. a TollGate test network) stay DHCP-configured and their subnet reachable
but carry NO default route (`dhcp4-overrides.use-routes: false`). Matching is by
MAC so the fragment is stable regardless of USB port / enx name.

Config (same file as net_priority.py):
  { "wired_metric": 100,
    "ethernet_allowlist_macs": ["<primary>"],
    "secondary_macs": ["<secondary>"] }

Usage: net_priority_netplan.py [--config PATH] [--write PATH]  (prints if no --write)
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys


def render(cfg: dict) -> str:
    primary = [m.lower() for m in cfg.get("ethernet_allowlist_macs", [])]
    secondary = [m.lower() for m in cfg.get("secondary_macs", [])]
    metric = int(cfg.get("wired_metric", 100))
    out = ["# Managed by role 88-net-priority. Do not hand-edit.",
           "# Primary NIC(s) carry the default; secondary NIC(s) are reachable but no default.",
           "network:", "  version: 2", "  ethernets:"]
    for i, mac in enumerate(primary):
        out += [f"    uplink-primary-{i}:",
                f'      match: {{macaddress: "{mac}"}}',
                "      dhcp4: true",
                "      dhcp-identifier: mac",
                "      dhcp4-overrides:",
                f"        route-metric: {metric}"]
    for i, mac in enumerate(secondary):
        out += [f"    uplink-secondary-{i}:",
                f'      match: {{macaddress: "{mac}"}}',
                "      dhcp4: true",
                "      dhcp-identifier: mac",
                "      dhcp4-overrides:",
                "        use-routes: false"]
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="state/fleet/net_priority.json")
    ap.add_argument("--write", default="")
    args = ap.parse_args(argv)
    try:
        cfg = json.loads(pathlib.Path(args.config).read_text())
    except Exception:
        print("net_priority_netplan: no config; no-op", file=sys.stderr)
        return 0
    text = render(cfg)
    if args.write:
        pathlib.Path(args.write).write_text(text)
        print(f"net_priority_netplan: wrote {args.write}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
