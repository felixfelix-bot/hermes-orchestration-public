#!/usr/bin/env python3
"""openwrt_lab_gate.py — advertise the OpenWrt VM lab only when it has headroom.

Exit 0 = a `router-smoke` job may be accepted on this host; exit 1 = not now.
Intended for `ci_lease.py` gating and as a pre-job check in the orchestrator so
jobs never land on a small lab host that cannot actually run the lab.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

DEFAULTS = {
    "ram_floor_mb": 3500,
    "lxd_thinpool": "ubuntu-vg/LXDThinPool",
    "thinpool_warn_percent": 80,
}


def _cfg() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads((Path.home() / ".hermes/bot/openwrt_lab.json").read_text()))
    except Exception:
        pass
    return cfg


def _mem_available_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 1 << 30


def _thinpool_percent(lv: str) -> float | None:
    try:
        r = subprocess.run(["sudo", "-n", "lvs", "--noheadings", "-o",
                            "data_percent", lv],
                           capture_output=True, text=True, timeout=15)
        return float(r.stdout.strip())
    except Exception:
        return None


def main() -> int:
    cfg = _cfg()
    mem = _mem_available_mb()
    if mem < int(cfg["ram_floor_mb"]):
        print(f"openwrt-lab-gate: no ({mem}MB < {cfg['ram_floor_mb']}MB)")
        return 1
    pct = _thinpool_percent(str(cfg["lxd_thinpool"]))
    if pct is not None and pct >= float(cfg["thinpool_warn_percent"]):
        print(f"openwrt-lab-gate: no (thinpool {pct:.0f}% >= {cfg['thinpool_warn_percent']}%)")
        return 1
    print("openwrt-lab-gate: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
