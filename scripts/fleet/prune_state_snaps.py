#!/usr/bin/env python3
"""Retention prune for state.db.snap-* files (fleet IaC copy).

Keeps the newest KEEP_RECENT snapshots plus the newest snapshot per UTC day for
the last DAILY_KEEP days, in each given directory. Prints what it deletes.

DAILY_KEEP=0 means KEEP NO DAILY SNAPSHOT. It used to mean the opposite: the
daily tier was spelled ``sorted(per_day)[-DAILY_KEEP:]`` and ``[-0:]`` is
``[0:]`` — the whole list — so 0 kept every calendar day, i.e. the tightest
budget performed no daily pruning at all (2026-10-10, found while pruning 1.9 GB
of worker-profile snapshots). Keeping every day is still available, but only
explicitly, via ``--all-days``.

Usage:
  prune_state_snaps.py KEEP_RECENT DAILY_KEEP DIR [DIR ...]
  prune_state_snaps.py 4 3 ~/.hermes/profiles/*/
  prune_state_snaps.py 1 0 ~/.hermes/profiles/worker-base   # keep 1, no daily
  prune_state_snaps.py 0 0 --all-days DIR                   # keep every day
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

SNAP_GLOB = "state.db.snap-*"
SIDECAR_SUFFIXES = ("-wal", "-shm")


def list_snaps(directory: Path) -> list[tuple[Path, float]]:
    """(path, mtime) for each snapshot in ``directory``, sidecars excluded."""
    out = []
    for p in directory.glob(SNAP_GLOB):
        if p.name.endswith(SIDECAR_SUFFIXES):
            continue
        try:
            out.append((p, p.stat().st_mtime))
        except OSError:
            continue
    return out


def select_keep(
    snaps: list[tuple[Path, float]],
    keep_recent: int,
    daily_keep: int,
    all_days: bool = False,
) -> set[Path]:
    """Pure retention policy: the snapshots to KEEP (unit-testable).

    The newest ``keep_recent`` are always kept. ``daily_keep`` additionally keeps
    the newest snapshot of each of the last ``daily_keep`` UTC days — and 0 keeps
    none, which is the whole point of the guard: ``[-0:]`` would keep them all.
    ``all_days`` keeps every calendar day on purpose (the old accidental
    behaviour, now opt-in).
    """
    ordered = sorted(snaps, key=lambda x: x[1], reverse=True)  # newest first
    keep: set[Path] = {p for p, _ in ordered[: max(0, keep_recent)]}
    if all_days or daily_keep != 0:
        per_day: dict[object, Path] = {}
        for p, mt in ordered:
            day = datetime.fromtimestamp(mt, timezone.utc).date()
            per_day.setdefault(day, p)
        days = sorted(per_day) if all_days else sorted(per_day)[-daily_keep:]
        for day in days:
            keep.add(per_day[day])
    return keep


def prune_dir(directory: Path, keep_recent: int, daily_keep: int,
              all_days: bool = False) -> tuple[int, int]:
    """Delete everything ``select_keep`` does not keep. -> (removed, freed bytes)."""
    snaps = list_snaps(directory)
    keep = select_keep(snaps, keep_recent, daily_keep, all_days)
    freed = 0
    removed = 0
    for p, _ in snaps:
        if p in keep:
            continue
        try:
            size = p.stat().st_size
            p.unlink()
            Path(str(p) + "-wal").unlink(missing_ok=True)
            Path(str(p) + "-shm").unlink(missing_ok=True)
            freed += size
            removed += 1
        except OSError as exc:
            print("  FAILED", p.name, exc)
    return removed, freed


def main(argv: list[str]) -> int:
    all_days = "--all-days" in argv
    args = [a for a in argv if a != "--all-days"]
    if len(args) < 3:
        print((__doc__ or "").strip(), file=sys.stderr)
        return 2
    keep_recent = int(args[0])
    daily_keep = int(args[1])
    if keep_recent < 0 or daily_keep < 0:
        print("KEEP_RECENT and DAILY_KEEP must be >= 0", file=sys.stderr)
        return 2
    for raw in args[2:]:
        d = Path(raw)
        removed, freed = prune_dir(d, keep_recent, daily_keep, all_days)
        print(f"{d}: kept={len(list_snaps(d))} removed={removed} "
              f"freed={freed / 1e9:.2f}GB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
