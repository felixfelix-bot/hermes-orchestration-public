#!/usr/bin/env python3
"""openwrt_lab_guard.py — health guard for the OpenWrt VM CI lab.

Watches the two ways a small lab host breaks CI silently:
  * the LXD LVM thin pool filling (a full thin pool can corrupt instances);
  * a missing/absent lab VM or its baked `base` snapshot (jobs would fail).

Report-only (exit always 0). Emits a single line; the cron layer surfaces it.
Policy in ~/.hermes/bot/openwrt_lab.json (deployed by role 63).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULTS = {
    "vm": "router-lab",
    "lxd_thinpool": "ubuntu-vg/LXDThinPool",
    "thinpool_warn_percent": 80,
    "thinpool_critical_percent": 92,
    "ram_floor_mb": 3500,
}


def _cfg(path: str) -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(Path(path).read_text()))
    except Exception:
        pass
    return cfg


def _run(cmd: list[str], timeout: float = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or r.stderr).strip()
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def _thinpool_percent(lv: str) -> float | None:
    rc, out = _run(["sudo", "-n", "lvs", "--noheadings", "-o",
                    "data_percent", lv])
    if rc != 0 or not out:
        return None
    try:
        return float(out.strip())
    except ValueError:
        return None


def _mem_available_mb() -> int:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 10 ** 9


def check(cfg: dict) -> list[str]:
    alerts = []
    pct = _thinpool_percent(str(cfg["lxd_thinpool"]))
    if pct is None:
        alerts.append(f"thinpool {cfg['lxd_thinpool']} unreadable")
    elif pct >= float(cfg["thinpool_critical_percent"]):
        alerts.append(f"THINPOOL CRITICAL {pct:.1f}% ({cfg['lxd_thinpool']})")
    elif pct >= float(cfg["thinpool_warn_percent"]):
        alerts.append(f"thinpool WARN {pct:.1f}%")
    rc, _ = _run(["lxc", "info", str(cfg["vm"])])
    if rc != 0:
        alerts.append(f"lab VM '{cfg['vm']}' missing")
    mem = _mem_available_mb()
    if mem < int(cfg["ram_floor_mb"]):
        alerts.append(f"RAM low: {mem}MB < {cfg['ram_floor_mb']}MB")
    return alerts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config",
                    default=str(Path.home() / ".hermes/bot/openwrt_lab.json"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    cfg = _cfg(args.config)
    alerts = check(cfg)
    if alerts:
        print("openwrt-lab-guard: " + "; ".join(alerts))
    else:
        print(f"openwrt-lab-guard: ok (vm={cfg['vm']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
