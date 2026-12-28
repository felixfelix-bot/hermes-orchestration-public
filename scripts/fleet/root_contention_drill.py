#!/usr/bin/env python3
"""root_contention_drill.py — prove LLM traffic survives CPU contention (Phase U4.7).

Runs on the root node: measures `/v1/models` latency at rest, then spawns N CPU
hogs inside a low-weight cgroup scope (CPUWeight=50, matching dispatched
workers) and measures again. With the serving set at CPUWeight=1000 the proxy
should keep serving; fail if its latency degrades past the allowed factor.

No production impact: the hogs are a transient user scope, stopped at the end.

Usage: root_contention_drill.py [--port 9099] [--samples 15] [--workers N]
                               [--allow-factor 3.0] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.request

UNIT = "root-contention-hogs"
HOG_WEIGHT = os.environ.get("FLEET_TASK_CPU_WEIGHT", "50")


def _http_ms(url: str, timeout: int = 10) -> float | None:
    t = time.monotonic()
    try:
        urllib.request.urlopen(url, timeout=timeout).read(64)
        return (time.monotonic() - t) * 1000.0
    except Exception:
        return None


def _sample(url: str, n: int) -> float | None:
    xs = [x for _ in range(n) if (x := _http_ms(url)) is not None]
    return round(statistics.median(xs), 1) if xs else None


def _start_hogs(workers: int) -> bool:
    cmd = ["systemd-run", "--user", "--quiet", "--collect", "--unit", UNIT,
           "-p", f"CPUWeight={HOG_WEIGHT}", "--", "bash", "-c",
           f"for i in $(seq {workers}); do yes > /dev/null & done; wait"]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(2.0)
        return True
    except Exception:
        return False


def _stop_hogs() -> None:
    for c in (["systemctl", "--user", "stop", UNIT],
              ["systemctl", "--user", "reset-failed", UNIT]):
        try:
            subprocess.run(c, capture_output=True, text=True, timeout=15)
        except Exception:
            pass


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Root CPU-contention drill (U4.7)")
    ap.add_argument("--url", default="http://127.0.0.1:9099/v1/models")
    ap.add_argument("--samples", type=int, default=15)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 4)
    ap.add_argument("--allow-factor", type=float, default=3.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    base = _sample(args.url, args.samples)
    if base is None:
        print(json.dumps({"ok": False, "error": "proxy not reachable at rest",
                          "url": args.url}) if args.json else f"FAIL: {args.url} unreachable")
        return 1
    started = _start_hogs(args.workers)
    try:
        during = _sample(args.url, args.samples)
    finally:
        _stop_hogs()
    if during is None:
        verdict = {"ok": False, "error": "proxy stopped answering under load",
                   "baseline_ms": base, "during_ms": None}
    else:
        limit = max(base * args.allow_factor, base + 50.0)
        verdict = {"ok": during <= limit, "baseline_ms": base, "during_ms": during,
                   "limit_ms": round(limit, 1), "allow_factor": args.allow_factor,
                   "workers": args.workers, "hog_weight": HOG_WEIGHT,
                   "hogs_started": started, "url": args.url}
    if args.json:
        print(json.dumps(verdict))
    else:
        print(f"{'PASS' if verdict['ok'] else 'FAIL'} contention: "
              f"baseline={verdict.get('baseline_ms')}ms during={verdict.get('during_ms')}ms "
              f"limit={verdict.get('limit_ms')}ms ({args.workers} hogs @CPUWeight={HOG_WEIGHT})")
    return 0 if verdict["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
