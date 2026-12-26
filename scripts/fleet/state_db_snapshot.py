#!/usr/bin/env python3
"""state_db_snapshot.py — periodic consistent snapshots of profile state.db files.

Recovery quality at the 2026-09-28 incident depended on how recent a clean copy
existed. This job writes a SQLite backup-API snapshot (WAL-safe) of every profile
`state.db` and keeps:

  * the newest ``KEEP_RECENT`` snapshots (≈24 h at 15-min cadence), and
  * the newest snapshot per calendar day for the last ``DAILY_KEEP`` days,
  * but never more than ``MAX_SNAP_BYTES`` of snapshots per profile directory,
  * never a single snapshot larger than ``MAX_SNAP_BYTES`` (a database above the
    cap is skipped; the compressed backup job covers it), and
  * it creates no new snapshot at all while the filesystem holds less than
    ``MIN_FREE_GB`` free (it still prunes).

The byte cap and the free-space guard exist because counting snapshots is not a
disk budget. Retention was already lowered once (24+7 → 8+3, see the systemd
drop-in) when a 296 MB manager state.db made the count cost ~9 GB/profile and
filled a 233 GB disk; by 2026-10-07 the manager state.db had grown to 650 MB, so
the same count cost ~5.4 GB/profile again, / hit 96% full, and the machine
started failing session writes with `disk full: session storage could not be
written` — which killed background-delegation final reports. A byte cap scales
with the database; a count does not.

Snapshots use the same ``state.db.snap-<epoch>`` naming as
``scripts/engine/db_health_check.py`` so either pruner can see them.

Usage:
  state_db_snapshot.py            # snapshot all profiles (staggered)
  state_db_snapshot.py --json
  state_db_snapshot.py --profile manager
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from state_db_health import find_state_dbs, selected, snapshot_db  # noqa: E402

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
RESULT = BOT / "state_db_snapshot.json"
POLICY = BOT / "state_db_guard.json"

# Count budget: a manager state.db is ~271 MB, so KEEP_RECENT=96 costs ~26 GB of
# steady-state disk per rolling profile. 24 recent (~6 h at 15-min cadence) plus
# 7 daily snapshots is the same recovery shape at a quarter of the disk, and the
# systemd unit lowers it further.
KEEP_RECENT = int(os.environ.get("STATE_DB_SNAPSHOT_KEEP_RECENT", "24"))
DAILY_KEEP = int(os.environ.get("STATE_DB_SNAPSHOT_DAILY_KEEP", "7"))
# Byte budget (GB-friendly). This is a PER-FILE cap as well as a per-profile
# corpus budget: a snapshot larger than this is never created. The corpus rule
# alone cannot bound a single copy (the newest snapshot is always kept), so on
# 2026-11-03 the 3.3 GB manager DB produced a 3.1 GB snapshot every run even
# though the cap was 1.5 GiB. The compressed backup job is the bounded fallback
# for databases this large.
MAX_SNAP_BYTES = int(
    os.environ.get("STATE_DB_SNAPSHOT_MAX_BYTES", str(1536 * 1024 * 1024)))
# Refuse to write a new snapshot when the target filesystem has less than this
# much free space. Pruning still runs, so a tick that skips can recover space.
MIN_FREE_GB = float(os.environ.get("STATE_DB_SNAPSHOT_MIN_FREE_GB", "10"))
STAGGER_S = float(os.environ.get("STATE_DB_SNAPSHOT_STAGGER_S", "2"))
MIN_SNAPSHOT_BYTES = int(os.environ.get("STATE_DB_SNAPSHOT_MIN_BYTES", "1"))
# Hard ceiling independent of the byte budget. The byte cap can be defeated by a
# single snapshot larger than MAX_SNAP_BYTES (the newest is never deleted), and a
# service that fails before it prunes would otherwise accumulate forever — the
# 2026-10-13 node-f incident: 81 manager snapshots ≈ 121 GB filled `/` to 100 %
# because the unit was failing under disk pressure and never ran its prune step.
HARD_MAX_COUNT = int(os.environ.get("STATE_DB_SNAPSHOT_HARD_MAX", "6"))
# Skip profiles that have not been written since their newest snapshot. A
# snapshot is a full copy of the DB, so re-copying an unwritten DB only
# re-creates bytes we already hold — and because each idle profile directory
# ends up with a *fresh* copy every tick, no retained-N setting can ever free
# it (2026-10-10: 10 idle worker profiles, 1.9 GB, all re-copied in one run
# 12.3 h after the profiles were last written). Idle profiles instead keep
# exactly one restore point, which is pruned by `prune_idle` below.
SKIP_IDLE = os.environ.get("STATE_DB_SNAPSHOT_SKIP_IDLE", "1").strip().lower() \
    not in ("0", "false", "no", "")

# Rolling profiles are snapshotted every tick; daily profiles once per day. The
# rest (dozens of per-task worktree profiles) are not backed up — they are
# ephemeral and copying them every 15 min would dominate the node's I/O.
DEFAULT_ROLLING = ["manager", "default"]
DEFAULT_DAILY = ["worker-admin", "worker-base", "worker-heavy", "worker-reviewer"]


def free_gb(path: Path) -> float:
    """Free space in GB on the filesystem holding ``path`` (inf if unknown)."""
    try:
        return shutil.disk_usage(str(path)).free / 1e9
    except OSError:
        return float("inf")


def select_for_deletion(
    snaps: list[tuple[Path, float]],
    keep_recent: int,
    daily_keep: int,
    max_bytes: int | None = None,
    sizes: dict[Path, int] | None = None,
    max_count: int | None = None,
) -> list[Path]:
    """Pure retention policy (unit-testable).

    ``snaps`` is a list of (path, mtime). Keeps the newest ``keep_recent`` plus
    the newest per UTC day for the last ``daily_keep`` days; returns the rest.

    ``daily_keep`` of 0 means *keep no daily snapshot*. It must never be spelled
    ``sorted(per_day)[-daily_keep:]``: ``[-0:]`` is ``[0:]`` — the whole list —
    so the tightest possible budget kept every day instead of none (fixed
    2026-10-10). ``keep_recent`` of 0 is the same contract.

    When ``max_bytes`` is given, the kept set is then trimmed oldest-first until
    it fits the byte budget as well. The newest snapshot is never deleted, so a
    single oversized snapshot still leaves you one recovery point. When
    ``max_count`` is given, at most that many snapshots survive.
    """
    ordered = sorted(snaps, key=lambda x: x[1], reverse=True)  # newest first
    keep: set[Path] = {p for p, _ in ordered[: max(0, keep_recent)]}
    per_day: dict[object, Path] = {}
    for p, mt in ordered:
        day = datetime.fromtimestamp(mt, timezone.utc).date()
        per_day.setdefault(day, p)
    if daily_keep > 0:
        for day in sorted(per_day)[-daily_keep:]:
            keep.add(per_day[day])
    doomed = [p for p, _ in ordered if p not in keep]

    if max_bytes is not None and max_bytes >= 0:
        def _size(p: Path) -> int:
            if sizes and p in sizes:
                return sizes[p]
            try:
                return p.stat().st_size
            except OSError:
                return 0

        kept = [p for p, _ in ordered if p in keep]  # newest first
        newest = kept[0] if kept else None
        total = sum(_size(p) for p in kept)
        for p in reversed(kept):  # oldest first
            if total <= max_bytes:
                break
            if p is newest:
                continue
            doomed.append(p)
            keep.discard(p)
            total -= _size(p)

    if max_count is not None and max_count >= 0:
        survivors = [p for p, _ in ordered if p in keep]  # newest first
        for p in survivors[max_count:]:
            if p not in doomed:
                doomed.append(p)
                keep.discard(p)
    return doomed


def list_snaps(profile_dir: Path) -> list[tuple[Path, float]]:
    """(path, mtime) for every snapshot in ``profile_dir``, sidecars excluded."""
    snaps = []
    for p in profile_dir.glob("state.db.snap-*"):
        if p.name.endswith(("-wal", "-shm")):
            continue
        try:
            snaps.append((p, p.stat().st_mtime))
        except OSError:
            continue
    return snaps


def _delete(paths: list[Path]) -> list[str]:
    """Unlink snapshots and their -wal/-shm sidecars; returns the names removed."""
    removed = []
    for p in paths:
        try:
            p.unlink()
            Path(str(p) + "-wal").unlink(missing_ok=True)
            Path(str(p) + "-shm").unlink(missing_ok=True)
            removed.append(p.name)
        except OSError:
            pass
    return removed


def last_write_mtime(path: Path) -> float:
    """Newest mtime across ``state.db`` and its -wal/-shm sidecars (0.0 if none).

    The sidecars matter: in WAL mode a write lands in ``state.db-wal`` and the
    main file's mtime can stay put, so reading only ``state.db`` would call an
    actively-written profile idle and silently stop backing it up.
    """
    newest = 0.0
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            newest = max(newest, candidate.stat().st_mtime)
        except OSError:
            continue
    return newest


def newest_snapshot(profile_dir: Path) -> Path | None:
    snaps = list_snaps(profile_dir)
    if not snaps:
        return None
    return max(snaps, key=lambda x: x[1])[0]


def is_idle(path: Path, snap: Path | None) -> bool:
    """True when the profile has not been written since ``snap`` was taken.

    Unknown/absent data is never called idle: no snapshot at all, or an
    unreadable one, must still produce a fresh copy (fail towards having a
    restore point, never towards having none).
    """
    if snap is None:
        return False
    try:
        snap_mtime = snap.stat().st_mtime
    except OSError:
        return False
    writes = last_write_mtime(path)
    if writes <= 0.0:  # can't prove idleness -> snapshot it
        return False
    return writes <= snap_mtime


def select_idle_surplus(snaps: list[tuple[Path, float]]) -> list[Path]:
    """All snapshots but the newest: the retention shape for an idle profile.

    An idle profile needs exactly one restore point. Because every copy is
    byte-identical to the DB (nothing was written between them), the extras are
    pure duplicate cost that no count/byte policy can reach while the profile
    directory is still "fresh" (2026-10-10).
    """
    ordered = sorted(snaps, key=lambda x: x[1], reverse=True)
    return [p for p, _ in ordered[1:]]


def prune(
    profile_dir: Path,
    keep_recent: int,
    daily_keep: int,
    max_bytes: int | None = None,
    max_count: int | None = None,
) -> list[str]:
    return _delete(select_for_deletion(
        list_snaps(profile_dir), keep_recent, daily_keep, max_bytes,
        max_count=max_count))


def prune_idle(profile_dir: Path) -> list[str]:
    """Collapse an idle profile's snapshots down to the newest one."""
    return _delete(select_idle_surplus(list_snaps(profile_dir)))


def snapshot_one(path: Path) -> dict:
    try:
        if path.stat().st_size < MIN_SNAPSHOT_BYTES:
            return {"path": str(path), "ok": False, "detail": "empty/too small"}
    except OSError as exc:
        return {"path": str(path), "ok": False, "detail": f"stat failed: {exc}"}
    dst = path.parent / f"state.db.snap-{int(time.time())}"
    try:
        snapshot_db(path, dst)
    except Exception as exc:  # noqa: BLE001
        for suffix in ("", "-wal", "-shm"):
            Path(str(dst) + suffix).unlink(missing_ok=True)
        return {"path": str(path), "ok": False, "detail": f"snapshot failed: {exc}"}
    return {"path": str(path), "snap": dst.name, "ok": True,
            "bytes": dst.stat().st_size}


def has_snapshot_today(path: Path) -> bool:
    today = datetime.now(timezone.utc).date()
    for p in path.parent.glob("state.db.snap-*"):
        if p.name.endswith(("-wal", "-shm")):
            continue
        try:
            if datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).date() == today:
                return True
        except OSError:
            continue
    return False


def _policy() -> dict:
    try:
        return json.loads(POLICY.read_text())
    except Exception:
        return {}


def _targets(profile: str | None) -> list[tuple[str, Path]]:
    if profile:
        return find_state_dbs(profile)
    policy = _policy()
    rolling = policy.get("rolling_snapshot_profiles", DEFAULT_ROLLING)
    daily = policy.get("daily_snapshot_profiles", DEFAULT_DAILY)
    out = []
    for name, path in find_state_dbs(None, []):
        if selected(rolling, name):
            out.append((name, path))
        elif selected(daily, name) and not has_snapshot_today(path):
            out.append((name, path))
    return out


def run(profile: str | None = None) -> dict:
    results = []
    dbs = _targets(profile)
    for idx, (name, path) in enumerate(dbs):
        if idx and STAGGER_S > 0:
            time.sleep(STAGGER_S)
        # Prune BEFORE copying so an over-budget profile frees its space first.
        removed = prune(path.parent, KEEP_RECENT, DAILY_KEEP, MAX_SNAP_BYTES, HARD_MAX_COUNT)
        # Per-file cap: never create a copy bigger than the budget. Keeping the
        # newest copy forever made a multi-GB DB reproduce an oversized snapshot
        # on every tick (2026-11-03: 3.1 GB manager snapshot vs 1.5 GiB cap).
        try:
            source_bytes = path.stat().st_size
        except OSError:
            source_bytes = 0
        if MAX_SNAP_BYTES > 0 and source_bytes > MAX_SNAP_BYTES:
            results.append({
                "path": str(path), "profile": name, "ok": True,
                "skipped": "too_large",
                "source_bytes": source_bytes,
                "max_snap_bytes": MAX_SNAP_BYTES,
                "removed": removed,
            })
            continue
        avail = free_gb(path.parent)
        if avail < MIN_FREE_GB:
            results.append({
                "path": str(path), "profile": name, "ok": True,
                "skipped": "low_disk", "free_gb": round(avail, 2),
                "removed": removed,
            })
            continue
        # An unwritten profile's snapshot is already current: copying it again
        # recreates bytes we hold and keeps making the copy "newest", so no
        # retained-N setting can ever free it (BUG 2). Keep the one restore
        # point we have and collapse any surplus duplicates.
        if SKIP_IDLE:
            current = newest_snapshot(path.parent)
            if is_idle(path, current):
                removed += prune_idle(path.parent)
                results.append({
                    "path": str(path), "profile": name, "ok": True,
                    "skipped": "idle", "snap": current.name if current else None,
                    "removed": removed,
                    "free_gb": round(free_gb(path.parent), 2),
                })
                continue
        res = snapshot_one(path)
        res["profile"] = name
        if res.get("ok"):
            res["removed"] = removed + prune(
                path.parent, KEEP_RECENT, DAILY_KEEP, MAX_SNAP_BYTES, HARD_MAX_COUNT)
            res["free_gb"] = round(free_gb(path.parent), 2)
        results.append(res)
    out = {"ts": time.time(),
           "iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "free_gb": round(free_gb(HERMES), 2),
           "max_snap_bytes": MAX_SNAP_BYTES,
           "min_free_gb": MIN_FREE_GB,
           "snapshots": results,
           "ok": all(r.get("ok") for r in results) if results else True}
    try:
        BOT.mkdir(parents=True, exist_ok=True)
        RESULT.write_text(json.dumps(out, indent=2) + "\n")
    except OSError:
        pass
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="state.db snapshot + retention")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--profile", default=None)
    args = ap.parse_args(argv)
    result = run(args.profile)
    if args.json:
        print(json.dumps(result, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
