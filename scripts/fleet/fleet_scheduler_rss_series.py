#!/usr/bin/env python3
"""Post-fix RSS/CPU series for the live fleet_scheduler.py process.

Card t_a65c116c deliverable 1: sample `ps -o rss` every 60 s for >= 30 min and
emit the series as a committed artifact.  This is the POST-FIX half; the
pre-fix half is reports/fleet-scheduler-rss-rss-series-2026-10-10.tsv.

Read-only: samples /proc and the systemd user unit.  No writes to the process.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

UNIT = "fleet-scheduler.service"


def find_pid() -> int | None:
    """PID of the live scheduler, from systemd first (the unit is authoritative)."""
    try:
        out = subprocess.run(
            ["systemctl", "--user", "show", UNIT, "-p", "MainPID", "--value"],
            capture_output=True, text=True, timeout=10,
        ).stdout.strip()
        if out.isdigit() and int(out) > 0:
            return int(out)
    except Exception:
        pass
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().decode(errors="replace")
        except OSError:
            continue
        if "fleet_scheduler.py" in cmd:
            return int(entry.name)
    return None


def cgroup_mem(pid: int) -> tuple[int | None, int | None, int | None]:
    """(memory.current, memory.peak, memory.high) bytes for the unit, or Nones."""
    vals = {}
    for key, prop in (("current", "MemoryCurrent"), ("peak", "MemoryPeak"),
                      ("high", "MemoryHigh")):
        try:
            raw = subprocess.run(
                ["systemctl", "--user", "show", UNIT, "-p", prop, "--value"],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
            vals[key] = int(raw) if raw.isdigit() else None
        except Exception:
            vals[key] = None
    return vals["current"], vals["peak"], vals["high"]


def sample(pid: int) -> dict:
    row = {"pid": pid}
    try:
        ps = subprocess.run(
            ["ps", "-o", "rss=,vsz=,pcpu=,nlwp=", "-p", str(pid)],
            capture_output=True, text=True, timeout=10,
        ).stdout.split()
        row["rss_kb"] = int(ps[0])
        row["vsz_kb"] = int(ps[1])
        row["pcpu"] = float(ps[2])
        row["threads"] = int(ps[3])
    except Exception as exc:
        row["error"] = f"ps: {exc}"
    # kernel-authoritative VmRSS/VmData + cumulative CPU time
    try:
        status = Path(f"/proc/{pid}/status").read_text()
        for line in status.splitlines():
            if line.startswith("VmRSS:"):
                row["vmrss_kb"] = int(line.split()[1])
            elif line.startswith("VmData:"):
                row["vmdata_kb"] = int(line.split()[1])
            elif line.startswith("VmPeak:"):
                row["vmpeak_kb"] = int(line.split()[1])
    except OSError as exc:
        row["status_error"] = str(exc)
    try:
        row["fd_count"] = len(os.listdir(f"/proc/{pid}/fd"))
    except OSError:
        pass
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().split()
        row["cpu_ticks"] = int(stat[13]) + int(stat[14])  # utime + stime
    except OSError:
        pass
    try:
        row["read_bytes"] = int(
            [l for l in Path(f"/proc/{pid}/io").read_text().splitlines()
             if l.startswith("read_bytes:")][0].split()[1])
    except Exception:
        pass
    cur, peak, high = cgroup_mem(pid)
    row["cgroup_current"] = cur
    row["cgroup_peak"] = peak
    row["cgroup_high"] = high
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=36)
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    header = ["ts", "epoch", "pid", "rss_kb", "vmrss_kb", "vmdata_kb", "vsz_kb",
              "pcpu", "threads", "fd_count", "cpu_ticks", "read_bytes",
              "cgroup_current", "cgroup_peak", "cgroup_high"]
    lines = ["\t".join(header)]

    pid = None
    for i in range(args.samples):
        if pid is None or not Path(f"/proc/{pid}").exists():
            pid = find_pid()
        vals = [""] * len(header)
        if pid is None:
            vals[0] = "NOPROC"
        else:
            now = dt.datetime.now().astimezone()
            row = sample(pid)
            vals[0] = now.isoformat(timespec="seconds")
            vals[1] = str(int(time.time()))
            for idx, key in enumerate(header[2:], start=2):
                v = row.get(key)
                vals[idx] = "" if v is None else str(v)   # keep the row full-width
        lines.append("\t".join(vals))
        print(lines[-1], flush=True)
        if i != args.samples - 1:
            time.sleep(args.interval)


    out.write_text("\n".join(lines) + "\nDONE\n")
    print(f"wrote {out} ({args.samples} samples)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
