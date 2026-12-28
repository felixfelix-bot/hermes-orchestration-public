#!/usr/bin/env python3
"""cron_retire.py — retire obsolete cron jobs + dedupe (ADR-004).

Retirement is **reversible**: retired jobs are removed from ``jobs.json`` and
appended to ``jobs.json.retired-<ts>`` (never hard-deleted). Duplicate-name jobs
keep the newest (by ``created_at``, then array order) and the rest are retired.

Dry-run by default; pass ``--apply`` to write. Never touches ``enabled`` jobs
that are not named. Uses ``.jobs.lock`` if present (best-effort).

Usage:
    cron_retire.py --jobs <cron_hermes_home>/cron/jobs.json \
        --retire cf-wr632ax-alive-watch balloon-sub-manager-pulse \
        --dedupe --apply
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path


def load_jobs(path: Path) -> list[dict]:
    """Return the jobs list from either a bare list or a ``{"jobs": [...]}`` dict."""
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return data
    return data.get("jobs", [])


def _load_container(path: Path) -> tuple[list[dict], dict | None]:
    """Return (jobs, wrapper). *wrapper* is the original dict (minus re-read) or
    None when the file is a bare list — so we can write back the same shape."""
    data = json.loads(path.read_text())
    if isinstance(data, list):
        return data, None
    return data.get("jobs", []), data


def _created_key(job: dict) -> str:
    return str(job.get("created_at") or "")


def retire(jobs: list[dict], names: list[str]) -> tuple[list[dict], list[dict]]:
    """Split (kept, retired) by job name."""
    wanted = {n for n in names if n}
    kept, retired = [], []
    for j in jobs:
        (retired if j.get("name") in wanted else kept).append(j)
    return kept, retired


def dedupe(jobs: list[dict], *, names: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Drop duplicate-name jobs, keeping the newest per name.

    Only considers names in *names* when provided (else all names).
    """
    scope = set(names) if names else None
    best: dict[str, int] = {}
    for idx, j in enumerate(jobs):
        name = j.get("name")
        if not name or (scope is not None and name not in scope):
            continue
        cur = best.get(name)
        if cur is None or _created_key(j) >= _created_key(jobs[cur]):
            best[name] = idx
    keep_idx = set(best.values())
    kept, dropped = [], []
    for idx, j in enumerate(jobs):
        name = j.get("name")
        if name in best and idx not in keep_idx:
            dropped.append(j)
        else:
            kept.append(j)
    return kept, dropped


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def apply(
    jobs_path: Path,
    *,
    retire_names: list[str],
    dedupe_names: list[str],
    ts: str | None = None,
    apply: bool = False,
) -> dict:
    ts = ts or time.strftime("%Y%m%d-%H%M%S")
    lock_path = jobs_path.parent / ".jobs.lock"
    report = {"retired": [], "deduped": [], "kept": 0, "applied": False}

    lock_fh = None
    try:
        lock_fh = open(lock_path, "a+")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
    except OSError:
        lock_fh = None

    try:
        jobs, wrapper = _load_container(jobs_path)
        kept, retired = retire(jobs, retire_names)
        kept, deduped = dedupe(kept, names=dedupe_names) if dedupe_names else (kept, [])
        report["retired"] = [j.get("name") for j in retired]
        report["deduped"] = [j.get("name") for j in deduped]
        report["kept"] = len(kept)
        if apply:
            removed = retired + deduped
            if removed:
                retired_path = jobs_path.with_name(f"{jobs_path.name}.retired-{ts}")
                prev = ""
                if retired_path.exists():
                    prev = retired_path.read_text().rstrip() + "\n"
                retired_path.write_text(prev + json.dumps(removed, indent=1) + "\n")
                os.chmod(retired_path, 0o600)
            # Preserve the original container shape (bare list vs {"jobs": [...],
            # "updated_at": ...}) so the scheduler keeps reading it.
            if wrapper is None:
                out: object = kept
            else:
                wrapper["jobs"] = kept
                wrapper["updated_at"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                out = wrapper
            _atomic_write(jobs_path, json.dumps(out, indent=1))
            report["applied"] = True
    finally:
        if lock_fh is not None:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Retire/dedupe cron jobs (reversible)")
    ap.add_argument("--jobs", required=True, help="path to jobs.json")
    ap.add_argument("--retire", nargs="*", default=[], help="job names to retire")
    ap.add_argument("--dedupe", nargs="*", default=[], help="names to dedupe (newest kept)")
    ap.add_argument("--timestamp", default=None)
    ap.add_argument("--apply", action="store_true", help="write changes (default: dry-run)")
    args = ap.parse_args()

    rep = apply(
        Path(args.jobs).expanduser(),
        retire_names=args.retire,
        dedupe_names=args.dedupe,
        ts=args.timestamp,
        apply=args.apply,
    )
    print(json.dumps(rep, indent=2))
    if not args.apply:
        print("(dry-run — pass --apply to write)")


if __name__ == "__main__":
    main()
