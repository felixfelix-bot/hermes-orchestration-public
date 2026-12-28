#!/usr/bin/env python3
"""disk_growth.py — bounded per-directory growth sampler.

Records top-level directory sizes (``du -xk --max-depth=1``) for the configured
roots into JSONL, emits a GROWTH-ALERT when a directory grows more than
``--threshold-gb`` since its previous sample, and rotates records older than
``--keep-days``.

Bounded and honest:
  * only top-level directories, one ``du`` per root;
  * a failed/unreadable root is reported to stderr and does not abort the run;
  * exit 0 always; alerts are stdout (this is a no_agent cron surface).

Usage:
  disk_growth.py --once
  disk_growth.py --once --root /home --root /data --threshold-gb 2 --keep-days 30
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_ROOTS = ["/home", "/data"]
DEFAULT_OUT = "~/.hermes/state/disk_growth.jsonl"


def parse_du_kb(text: str) -> dict[str, int]:
    """Parse ``du -k`` output (``<kib>\t<path>``) into bytes keyed by path."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        if "\t" in line:
            kb, path = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            if len(parts) != 2:
                continue
            kb, path = parts
        try:
            out[path] = int(kb) * 1024
        except ValueError:
            continue
    return out


def sample_root(root: str, timeout: float = 120) -> dict[str, int]:
    proc = subprocess.run(
        ["du", "-xk", "--max-depth=1", root],
        capture_output=True, text=True, timeout=timeout,
    )
    # du exits 1 on partial permission errors but still prints what it could read.
    return parse_du_kb(proc.stdout)


def load_samples(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def latest_for(samples: list[dict], root: str) -> dict | None:
    for rec in reversed(samples):
        if rec.get("root") == root:
            return rec
    return None


def compute_alerts(prev: dict | None, curr: dict, threshold_bytes: int):
    if not prev:
        return []
    old = prev.get("dirs", {})
    alerts = []
    for path, size in curr.get("dirs", {}).items():
        delta = int(size) - int(old.get(path, size))
        if delta > 0 and delta >= threshold_bytes:
            alerts.append((path, delta))
    return alerts


def rotate(path: Path, keep_days: float, now: float | None = None) -> int:
    now = time.time() if now is None else now
    cutoff = now - keep_days * 86400
    samples = load_samples(path)
    kept = [rec for rec in samples if float(rec.get("ts", 0)) >= cutoff]
    removed = len(samples) - len(kept)
    if removed:
        tmp = path.with_suffix(path.suffix + ".tmp")
        body = "\n".join(json.dumps(rec, sort_keys=True) for rec in kept)
        tmp.write_text(body + ("\n" if body else ""))
        tmp.replace(path)
    return removed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="sample once (the timer mode)")
    ap.add_argument("--root", action="append", default=[], help="root to sample; repeatable")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--threshold-gb", type=float, default=2.0)
    ap.add_argument("--keep-days", type=float, default=30)
    ap.add_argument("--timeout", type=float, default=120)
    args = ap.parse_args(argv)

    roots = args.root or DEFAULT_ROOTS
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    samples = load_samples(out)
    threshold = int(args.threshold_gb * 1e9)
    now = time.time()
    sampled = 0

    for root in roots:
        if not Path(root).exists():
            continue
        try:
            dirs = sample_root(root, args.timeout)
        except Exception as exc:  # noqa: BLE001 — a sampler must never crash the timer
            print(f"[disk-growth] {root}: sample failed: {exc}", file=sys.stderr)
            continue
        if not dirs:
            continue
        curr = {"ts": now, "root": root, "dirs": dirs}
        for path, delta in compute_alerts(latest_for(samples, root), curr, threshold):
            print(f"GROWTH-ALERT {root} {path} +{delta / 1e9:.2f}G since previous sample")
        with out.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(curr, sort_keys=True) + "\n")
        samples.append(curr)
        sampled += 1

    removed = rotate(out, args.keep_days, now)
    print(f"[disk-growth] sampled={sampled} rotated={removed} out={out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
