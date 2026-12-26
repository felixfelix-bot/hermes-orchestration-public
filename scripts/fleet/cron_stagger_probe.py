#!/usr/bin/env python3
"""cron_stagger_probe.py — cheap (no-LLM) scheduler-collision probe.

Measures the BURST, not just the average: /proc/loadavg field 5 is the
most-recently-allocated PID, so the delta between two samples is the exact
number of forks in that interval. A scheduler whose jobs are aligned (cron
*/5, systemd OnCalendar at :00) shows a spiky fork rate; a staggered one is
flat.

Samples once per second and prints a machine-readable record per sample:

    {ts, load1, runnable, last_pid, forks, io_full10, io_some10,
     mem_avail_kb, swap_used_kb, proc_count}

plus a summary: peak/mean forks-per-second, the top-N burst seconds, and
mean/peak /proc/pressure/io `full avg10`.

Usage:
    cron_stagger_probe.py --seconds 360 [--interval 1] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path


def _read(path: str) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def pressure_full_avg10(kind: str) -> float:
    """`/proc/pressure/io` -> the `full avg10=` percentage (0.0 if absent)."""
    for line in _read(f"/proc/pressure/{kind}").splitlines():
        if line.startswith("full"):
            for tok in line.split():
                if tok.startswith("avg10="):
                    try:
                        return float(tok.split("=", 1)[1])
                    except ValueError:
                        return 0.0
    return 0.0


def pressure_some_avg10(kind: str) -> float:
    for line in _read(f"/proc/pressure/{kind}").splitlines():
        if line.startswith("some"):
            for tok in line.split():
                if tok.startswith("avg10="):
                    try:
                        return float(tok.split("=", 1)[1])
                    except ValueError:
                        return 0.0
    return 0.0


def meminfo() -> tuple[int, int]:
    """(MemAvailable kB, SwapTotal-SwapFree kB)."""
    avail = 0
    swap_used = 0
    total = free = 0
    for line in _read("/proc/meminfo").splitlines():
        if line.startswith("MemAvailable:"):
            avail = int(line.split()[1])
        elif line.startswith("SwapTotal:"):
            total = int(line.split()[1])
        elif line.startswith("SwapFree:"):
            free = int(line.split()[1])
    swap_used = max(0, total - free)
    return avail, swap_used


def hermes_procs() -> int:
    n = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        cmd = _read(f"/proc/{pid}/cmdline")
        if "hermes" in cmd:
            n += 1
    return n


def sample(prev_pid: int | None) -> dict:
    load1, _l5, _l15, runq = _read("/proc/loadavg").split()[:4]
    runnable, total = runq.split("/")
    last_pid = int(_read("/proc/sys/kernel/ns_last_pid").strip() or 0)
    forks = 0 if prev_pid is None else max(0, last_pid - prev_pid)
    avail, swap_used = meminfo()
    return {
        "ts": time.time(),
        "load1": float(load1),
        "runnable": int(runnable),
        "threads": int(total),
        "last_pid": last_pid,
        "forks": forks,
        "io_full10": pressure_full_avg10("io"),
        "io_some10": pressure_some_avg10("io"),
        "mem_full10": pressure_full_avg10("memory"),
        "mem_avail_kb": avail,
        "swap_used_kb": swap_used,
        "proc_count": hermes_procs(),
    }


def summarise(rows: list[dict]) -> dict:
    if not rows:
        return {}
    forks = [r["forks"] for r in rows]
    io_full = [r["io_full10"] for r in rows]
    top = sorted(rows, key=lambda r: r["forks"], reverse=True)[:10]
    hot = [r for r in rows if r["forks"] >= max(50, statistics.mean(forks) * 3)]
    return {
        "samples": len(rows),
        "seconds": round(rows[-1]["ts"] - rows[0]["ts"], 1),
        "forks_total": sum(forks),
        "forks_mean_per_s": round(statistics.mean(forks), 2),
        "forks_p95": sorted(forks)[int(len(forks) * 0.95) - 1],
        "forks_max": max(forks),
        "forks_burst_seconds": len(hot),
        "io_full_avg10_mean": round(statistics.mean(io_full), 2),
        "io_full_avg10_p95": sorted(io_full)[int(len(io_full) * 0.95) - 1],
        "io_full_avg10_max": max(io_full),
        "load1_mean": round(statistics.mean([r["load1"] for r in rows]), 2),
        "load1_max": max(r["load1"] for r in rows),
        "swap_used_kb_end": rows[-1]["swap_used_kb"],
        "swap_used_kb_max": max(r["swap_used_kb"] for r in rows),
        "top_bursts": [
            {
                "ts": r["ts"],
                "clock": time.strftime("%H:%M:%S", time.localtime(r["ts"])),
                "forks": r["forks"],
                "io_full10": r["io_full10"],
                "load1": r["load1"],
            }
            for r in top
        ],
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=360)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--json", default="")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    rows: list[dict] = []
    prev_pid = None
    deadline = time.time() + args.seconds
    while time.time() < deadline:
        row = sample(prev_pid)
        prev_pid = row["last_pid"]
        rows.append(row)
        if not args.quiet:
            print(json.dumps(row), flush=True)
        nxt = row["ts"] + args.interval
        if nxt > time.time():
            time.sleep(nxt - time.time())

    summary = summarise(rows)
    print(json.dumps({"summary": summary}), flush=True)
    if args.json:
        Path(args.json).write_text(json.dumps({"rows": rows, "summary": summary}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
