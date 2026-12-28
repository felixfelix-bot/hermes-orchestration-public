#!/usr/bin/env python3
"""net_priority.py — keep the fleet's intended wired uplink preferred and stop
stray ethernet adapters from hijacking the default route (2026-10-13).

Incident: node-a accumulated many USB ethernet adapters; a freshly-plugged one
came up on a foreign network (10.17.173.x) and confused routing/DNS. Policy:
  * ethernet devices whose MAC is in the allowlist are the intended uplinks →
    their NM connection gets `ipv4.route-metric = wired_metric` (low = preferred);
  * any OTHER ethernet device's connection gets `autoconnect = no` (no auto-hijack);
  * the Wi-Fi connection gets `ipv4.route-metric = wifi_metric` (backup).

Report-only by default; `--apply` performs the changes. Idempotent.

Config (state/fleet/net_priority.json):
  { "wired_metric": 100, "wifi_metric": 600,
    "ethernet_allowlist_macs": ["8c:16:45:0d:6f:c5", ...] }

Usage: net_priority.py [--config PATH] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys

DEFAULT_CFG = "state/fleet/net_priority.json"


def _run(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=20).stdout
    except Exception:
        return ""


def parse_devices(nmcli_out: str) -> list[dict]:
    """Parse `nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device status`."""
    devs = []
    for ln in nmcli_out.splitlines():
        parts = ln.split(":")
        if len(parts) < 4:
            continue
        dev, typ, state, conn = parts[0], parts[1], parts[2], ":".join(parts[3:])
        devs.append({"device": dev, "type": typ, "state": state, "connection": conn})
    return devs


def mac_of(dev: str) -> str:
    try:
        return pathlib.Path(f"/sys/class/net/{dev}/address").read_text().strip().lower()
    except Exception:
        return ""


def plan(devices: list[dict], cfg: dict) -> list[dict]:
    """Pure: decide nmcli actions for each device."""
    allow = {m.lower() for m in cfg.get("ethernet_allowlist_macs", [])}
    wired_m = int(cfg.get("wired_metric", 100))
    wifi_m = int(cfg.get("wifi_metric", 600))
    actions = []
    for d in devices:
        if d["type"] == "ethernet":
            mac = mac_of(d["device"]).lower()
            if not d["connection"]:
                continue
            if mac in allow:
                actions.append({"connection": d["connection"], "device": d["device"],
                                "action": "set-metric", "metric": wired_m})
            else:
                actions.append({"connection": d["connection"], "device": d["device"],
                                "action": "no-autoconnect", "metric": None})
        elif d["type"] == "wifi" and d["connection"]:
            actions.append({"connection": d["connection"], "device": d["device"],
                            "action": "set-metric", "metric": wifi_m})
    return actions


def apply_actions(actions: list[dict]) -> int:
    changed = 0
    for a in actions:
        if a["action"] == "set-metric":
            _run(["nmcli", "connection", "modify", a["connection"],
                  "ipv4.route-metric", str(a["metric"])])
            _run(["nmcli", "connection", "up", a["connection"]])
        elif a["action"] == "no-autoconnect":
            _run(["nmcli", "connection", "modify", a["connection"],
                  "connection.autoconnect", "no"])
        changed += 1
    return changed


def load_cfg(path: str) -> dict:
    try:
        return json.loads(pathlib.Path(path).read_text())
    except Exception:
        return {}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=DEFAULT_CFG)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_cfg(args.config)
    devices = parse_devices(_run(["nmcli", "-t", "-f",
                                  "DEVICE,TYPE,STATE,CONNECTION", "device", "status"]))
    actions = plan(devices, cfg)
    if args.json:
        print(json.dumps(actions, indent=2))
    else:
        for a in actions:
            extra = f" metric={a['metric']}" if a["metric"] is not None else ""
            print(f"net_priority: {a['action']:14s} {a['connection']} "
                  f"({a['device']}){extra}")
    if args.apply and actions:
        print(f"net_priority: applied {apply_actions(actions)} change(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
