#!/usr/bin/env python3
"""netns_guard.py — detect (and optionally restore) PHYSICAL host NICs that
have been moved into a network namespace (2026-10-13).

A physical LAN interface must live in the default namespace. When a tool (e.g.
a physical router-test bench) does `ip link set <nic> netns <ns>` and does not
return it, the host silently loses that NIC — it vanishes from `ip link` /
`ifconfig` while still being "up" inside the netns. This happened on node-a
(the built-in I219 was stranded in a `probe_router` netns, Oct 12).

Virtual links (veth/tap/bridge/macvlan/…) legitimately live in netns; only a
PHYSICAL interface (one with a /sys/class/net/<if>/device backlink) in a netns
that is not explicitly allowed is an anomaly.

Usage:
  netns_guard.py [--config PATH] [--json] [--restore]
Exit: 0 clean, 3 anomalies found.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

DEFAULT_CFG = "state/fleet/netns_guard.json"
_VIRTUAL_PREFIXES = ("veth", "tap", "br-", "docker", "virbr", "macvtap",
                     "mvtest", "lo")


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=20).stdout
    except Exception:
        return ""


def list_netns() -> list[str]:
    out = _run(["ip", "-j", "netns", "list"])
    if out.strip():
        try:
            return [n["name"] for n in json.loads(out)]
        except Exception:
            pass
    # fallback: `ip netns list` -> "name (id: N)"
    return [ln.split()[0] for ln in _run(["ip", "netns", "list"]).splitlines()
            if ln.strip()]


def netns_links(ns: str) -> list[str]:
    out = _run(["ip", "-j", "netns", "exec", ns, "link", "show"])
    try:
        return [l["ifname"] for l in json.loads(out)]
    except Exception:
        return []


def is_physical(iface: str) -> bool:
    """A physical NIC exposes /sys/class/net/<iface>/device (a PCI/USB backlink)."""
    if any(iface.startswith(p) for p in _VIRTUAL_PREFIXES):
        return False
    return pathlib.Path(f"/sys/class/net/{iface}/device").exists()


def find_anomalies(expected_netns: list[str]) -> list[dict]:
    out = []
    for ns in list_netns():
        if ns in expected_netns:
            continue
        for iface in netns_links(ns):
            if is_physical(iface):
                out.append({"netns": ns, "iface": iface})
    return out


def restore(anomalies: list[dict]) -> int:
    moved = 0
    for a in anomalies:
        rc = subprocess.run(
            ["ip", "netns", "exec", a["netns"],
             "ip", "link", "set", a["iface"], "netns", "1"],
            capture_output=True, text=True).returncode
        if rc == 0:
            moved += 1
            # delete the netns only if it is now empty of non-lo links
            left = [i for i in netns_links(a["netns"]) if i != "lo"]
            if not left:
                subprocess.run(["ip", "netns", "del", a["netns"]],
                               capture_output=True)
    return moved


def load_expected(path: str) -> list[str]:
    try:
        return json.loads(pathlib.Path(path).read_text()).get("expected_netns", [])
    except Exception:
        return []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=DEFAULT_CFG)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--restore", action="store_true")
    args = ap.parse_args(argv)

    expected = load_expected(args.config)
    anomalies = find_anomalies(expected)
    if args.json:
        print(json.dumps({"expected_netns": expected, "anomalies": anomalies}))
    else:
        if not anomalies:
            print("netns_guard: clean (no physical NIC stranded in a netns)")
        for a in anomalies:
            print(f"netns_guard: ANOMALY physical NIC {a['iface']} stranded in "
                  f"netns '{a['netns']}'")
    if args.restore and anomalies:
        n = restore(anomalies)
        print(f"netns_guard: restored {n} interface(s) to the default namespace")
        return 0
    return 3 if anomalies else 0


if __name__ == "__main__":
    raise SystemExit(main())
