#!/usr/bin/env python3
"""Independent OLD-vs-NEW per-tick allocation benchmark — card t_a65c116c.

Deliverable 2 ("name the responsible data structure") and deliverable 3
("drives N ticks and asserts the container/RSS stays flat") ask for a
measurement of the *reader*, not just the live process.  This drives
`fleet_queue.fetch_private()` for all four tags over N ticks, on the real
on-disk ledgers, once with the pre-fix code (`613ce3dd^`) and once with the
current code, each in its own process, and reports:

  * per-tick tracemalloc peak allocation (the transient the card is about)
  * process VmRSS / VmPeak from /proc/self/status (kernel-authoritative)
  * bytes actually read from the ledgers (NEW exposes ledger_io_stats())

Read-only against the live tree: the ledgers are exposed through a temp
HERMES_HOME built from symlinks, and nothing is published.

Usage:
  fleet_scheduler_ab_bench.py --code-dir <dir> --hermes-home <dir> --ticks N
  fleet_scheduler_ab_bench.py --old-dir <worktree> --ticks 20   # runs both
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import tracemalloc
from pathlib import Path

TAGS = ("fleet-task", "fleet-claim", "fleet-done", "fleet-running")
LIMIT = 500


def _status_kb(field: str) -> int:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1])
    except OSError:
        pass
    return -1


def child(code_dir: str, hermes_home: str, ticks: int) -> int:
    """Run in a fresh process with `code_dir` first on sys.path."""
    os.environ["HERMES_HOME"] = hermes_home
    sys.path.insert(0, code_dir)
    import fleet_queue as fq  # type: ignore

    # Warm the interpreter and the module (import-time allocations are not the
    # leak we are measuring), then take the baseline.
    for tag in TAGS:
        try:
            fq.fetch_private(tag, LIMIT)
        except Exception:  # noqa: BLE001
            pass
    if hasattr(fq, "reset_ledger_cursors"):
        fq.reset_ledger_cursors()

    base_rss = _status_kb("VmRSS")
    per_tick_peak: list[int] = []
    per_tick_rss: list[int] = []
    io_before = fq.ledger_io_stats()["bytes"] if hasattr(fq, "ledger_io_stats") else None

    tracemalloc.start()
    for _ in range(ticks):
        tracemalloc.reset_peak()
        for tag in TAGS:
            fq.fetch_private(tag, LIMIT)
        cur, peak = tracemalloc.get_traced_memory()
        per_tick_peak.append(peak)
        per_tick_rss.append(_status_kb("VmRSS"))
    tracemalloc.stop()

    io_after = fq.ledger_io_stats()["bytes"] if hasattr(fq, "ledger_io_stats") else None
    out = {
        "code_dir": code_dir,
        "ticks": ticks,
        "rss_base_kb": base_rss,
        "rss_end_kb": _status_kb("VmRSS"),
        "vmpeak_kb": _status_kb("VmPeak"),
        "rss_max_kb": max(per_tick_rss),
        "peak_alloc_bytes_max": max(per_tick_peak),
        "peak_alloc_bytes_mean": sum(per_tick_peak) // max(1, len(per_tick_peak)),
        "peak_alloc_bytes_first": per_tick_peak[0],
        "peak_alloc_bytes_last": per_tick_peak[-1],
        "peak_alloc_series": per_tick_peak,
        "rss_series_kb": per_tick_rss,
        "ledger_bytes_read": (None if io_before is None else io_after - io_before),
        "ledger_files": len(fq._private_paths()),
        "ledger_total_bytes": sum(p.stat().st_size for p in fq._private_paths()
                                  if p.exists()),
    }
    print("RESULT_JSON " + json.dumps(out))
    return 0


def build_home(src: Path, dst: Path) -> None:
    """Mirror the live ledger layout into a temp HERMES_HOME using symlinks."""
    (dst / "bot" / "peers").mkdir(parents=True, exist_ok=True)
    (dst / "state" / "fleet-private").mkdir(parents=True, exist_ok=True)
    pairs = [
        (src / "bot" / "peers", dst / "bot" / "peers"),
        (src / "state" / "fleet-private", dst / "state" / "fleet-private"),
    ]
    n = 0
    for s, d in pairs:
        if not s.exists():
            continue
        for f in sorted(s.glob("events-*.jsonl")):
            link = d / f.name
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to(f)
            n += 1
    print(f"[bench] mirrored {n} ledgers from {src}", file=sys.stderr)


def run(code_dir: Path, home: Path, ticks: int) -> dict:
    proc = subprocess.run(
        [sys.executable, __file__, "--child", "--code-dir", str(code_dir),
         "--hermes-home", str(home), "--ticks", str(ticks)],
        capture_output=True, text=True, timeout=1800,
    )
    if proc.returncode != 0:
        print(proc.stdout[-3000:], proc.stderr[-3000:], file=sys.stderr)
        raise SystemExit(f"child failed rc={proc.returncode} for {code_dir}")
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT_JSON "):
            return json.loads(line[len("RESULT_JSON "):])
    raise SystemExit("no RESULT_JSON in child output")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--code-dir")
    ap.add_argument("--hermes-home")
    ap.add_argument("--ticks", type=int, default=20)
    ap.add_argument("--old-dir", help="worktree to extract 613ce3dd^ code from")
    ap.add_argument("--live-home", default=os.path.expanduser("~/.hermes"))
    ap.add_argument("--out", help="write the JSON result here")
    args = ap.parse_args()

    if args.child:
        return child(args.code_dir, args.hermes_home, args.ticks)

    tmp = Path(tempfile.mkdtemp(prefix="sched-ab-"))
    home = tmp / "hermes"
    build_home(Path(args.live_home), home)

    if not args.old_dir:
        raise SystemExit("--old-dir is required in the parent mode")
    new_dir = Path(args.old_dir) / "scripts" / "fleet"

    old_dir = tmp / "old"
    old_dir.mkdir(parents=True)
    for name in ("fleet_queue.py", "fleet_scheduler.py"):
        blob = subprocess.run(
            ["git", "-C", str(args.old_dir), "show", f"613ce3dd^:scripts/fleet/{name}"],
            capture_output=True, text=True)
        if blob.returncode != 0:
            raise SystemExit(
                f"--old-dir {args.old_dir} cannot supply the pre-fix code: "
                f"`git show 613ce3dd^:scripts/fleet/{name}` failed "
                f"({blob.stderr.strip().splitlines()[-1] if blob.stderr.strip() else 'rc=%d' % blob.returncode}). "
                f"Pass a hermes-orchestration worktree that contains 613ce3dd.")
        (old_dir / name).write_text(blob.stdout)
    print(f"[bench] extracted pre-fix code (613ce3dd^) -> {old_dir}", file=sys.stderr)


    res = {"ticks": args.ticks, "old": run(old_dir, home, args.ticks),
           "new": run(new_dir, home, args.ticks)}
    text = json.dumps(res, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
