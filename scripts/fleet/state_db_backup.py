#!/usr/bin/env python3
"""state_db_backup.py — compressed, verified, bounded backups of a Hermes state.db.

Why this exists
---------------
`state_db_snapshot.py` writes a *full* copy of every profile state.db. That is
fine for a small profile, but the manager DB is now ~3.3 GB. The snapshot byte
cap (`STATE_DB_SNAPSHOT_MAX_BYTES`, 1.5 GiB) correctly refuses to copy it — the
result is that the manager has **no backup at all**, and raising the cap would
recreate the 2026-11-03 disk-full outage (a single 3 GiB copy on a 96%-full LV).

This job backs up one database at a time using the SQLite online backup API,
optionally drops rebuildable FTS/trigram tables from the *copy*, compresses the
result with zstd, verifies it, and enforces both a byte cap and a free-space
gate. The newest archive is never deleted.

Usage
-----
  state_db_backup.py --db ~/.hermes/profiles/manager/state.db \
      --dest /mnt/cw-store/hermes-backups/manager --require-mount

Exit codes
----------
  0  success (or nothing to do)
  2  skipped by the free-space gate or a missing/unsafe destination
  3  source or copy failed integrity verification
  4  backup (copy) failed
  5  compression failed
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


class BackupError(RuntimeError):
    """Base class for a backup failure with a machine-readable reason."""


class GateError(BackupError):
    """Refused to start: not enough free space, or the destination is unsafe."""


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(str(path)).free


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _utc_stamp(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), tz=timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    )


def _private_file(path: Path) -> None:
    """Create the inode 0600 before SQLite opens it (transcripts are private)."""
    fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    os.close(fd)


def quick_check(path: Path) -> str:
    """Return the first quick_check row ('ok' on success). Read-only."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        row = conn.execute("PRAGMA quick_check(1)").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        conn.close()


def count_messages(path: Path) -> int | None:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        return int(conn.execute("SELECT count(*) FROM messages").fetchone()[0])
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def online_backup(src: Path, dst: Path, timeout_s: int = 1800) -> None:
    """Consistent copy via the SQLite backup API (WAL-safe, no checkpoint)."""
    _private_file(dst)
    deadline = time.monotonic() + timeout_s
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        dst_conn = sqlite3.connect(str(dst), timeout=30)
        try:
            def _progress(status, remaining, total):  # noqa: ANN001
                if time.monotonic() > deadline:
                    return 0
                return remaining

            src_conn.backup(dst_conn, progress=_progress, sleep=0.05)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    if time.monotonic() > deadline:
        raise TimeoutError(f"online backup exceeded {timeout_s}s")


def drop_rebuildable_indexes(db: Path) -> list[str]:
    """Drop FTS/trigram virtual tables + their triggers from the COPY.

    The FTS corpus is derived data: dropping it here cuts the archive by more
    than a third and it can be rebuilt after a restore. Only ever called on a
    backup copy, never on the live store.
    """
    conn = sqlite3.connect(str(db), timeout=30)
    dropped: list[str] = []
    try:
        objects = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name LIKE 'messages_fts%' OR name LIKE '%_fts_trigram%'"
        ).fetchall()
        # Drop VIRTUAL TABLES first. SQLite owns their shadow tables and removes
        # them in xDestroy. The shadow tables are not always listed after the
        # vtable in sqlite_master (the live manager DB has *_data before the
        # vtable), and dropping them first leaves a half-existing vtable whose
        # constructor fails on the next quick_check:
        #   vtable constructor failed: messages_fts_trigram
        vtables = [
            name
            for kind, name, sql in objects
            if kind == "table"
            and sql
            and sql.lstrip().upper().startswith("CREATE VIRTUAL TABLE")
        ]
        for name in vtables:
            conn.execute(f'DROP TABLE IF EXISTS "{name}"')
            dropped.append(name)
        # Normally gone with xDestroy; drop any orphan left by a partial schema.
        for kind, name, _sql in objects:
            if kind == "table" and name not in vtables:
                conn.execute(f'DROP TABLE IF EXISTS "{name}"')
                dropped.append(name)
        # Views and triggers over the dropped corpus must go too, or the copy
        # still references a missing vtable.
        for kind, name, sql in sorted(objects, key=lambda o: o[0] != "trigger"):
            if kind in ("view", "trigger") and sql and (
                "messages_fts" in sql or "_fts_trigram" in sql
            ):
                conn.execute(f'DROP {kind.upper()} IF EXISTS "{name}"')
                dropped.append(name)
        conn.commit()
        conn.execute("VACUUM")
    finally:
        conn.close()
    return dropped


def _mtime(path: Path) -> float:
    return path.stat().st_mtime


def select_for_deletion(
    archives: list[Path],
    keep_daily: int,
    keep_weekly: int,
    max_bytes: int,
) -> list[Path]:
    """Return archives to delete. Newest is always kept.

    Keeps one archive per calendar day for `keep_daily` days and one per ISO
    week for `keep_weekly` weeks, then trims the oldest non-newest entries until
    the corpus is under `max_bytes`.
    """
    if not archives:
        return []
    ordered = sorted(archives, key=_mtime)
    newest = ordered[-1]
    keep: set[Path] = {newest}

    by_day: dict[object, Path] = {}
    by_week: dict[object, Path] = {}
    for path in ordered:
        stamp = datetime.fromtimestamp(_mtime(path), tz=timezone.utc)
        by_day[stamp.date()] = path
        iso = stamp.isocalendar()
        by_week[(iso.year, iso.week)] = path

    for day in sorted(by_day, reverse=True)[: max(0, keep_daily)]:
        keep.add(by_day[day])
    for week in sorted(by_week, reverse=True)[: max(0, keep_weekly)]:
        keep.add(by_week[week])

    total = sum(p.stat().st_size for p in keep)
    for path in ordered:
        if total <= max_bytes:
            break
        if path is newest or path not in keep:
            continue
        keep.discard(path)
        total -= path.stat().st_size

    return [p for p in ordered if p not in keep]


def prune(dest: Path, keep_daily: int, keep_weekly: int, max_bytes: int) -> list[str]:
    archives = sorted(dest.glob("*.db.zst"), key=_mtime)
    removed: list[str] = []
    for path in select_for_deletion(archives, keep_daily, keep_weekly, max_bytes):
        try:
            path.unlink()
            manifest = path.with_name(path.name[: -len(".db.zst")] + ".json")
            if manifest.exists():
                manifest.unlink()
            removed.append(path.name)
        except OSError:
            pass
    return removed


def run(args: argparse.Namespace) -> dict:
    src = Path(args.db).expanduser().resolve()
    dest = Path(args.dest).expanduser().resolve()
    if not src.is_file():
        raise GateError(f"source database not found: {src}")
    dest.mkdir(parents=True, exist_ok=True)

    if args.require_mount and not os.path.ismount(dest):
        raise GateError(f"destination is not a mount point: {dest}")

    check = quick_check(src)
    if check != "ok":
        raise BackupError(f"source quick_check failed: {check}")

    size = src.stat().st_size
    reserve = int(args.min_free_gb * 1e9)
    needed = int(size * 1.4) + reserve
    free = free_bytes(dest)
    if free < needed:
        raise GateError(
            f"free-space gate: {free / 1e9:.1f}G free, need {needed / 1e9:.1f}G"
        )

    stem = f"manager-{_utc_stamp()}"
    raw = dest / f".{stem}.tmp.db"
    archive = dest / f"{stem}.db.zst"
    tmp_archive = dest / f".{stem}.tmp.zst"

    try:
        online_backup(src, raw, timeout_s=args.timeout)
        dropped: list[str] = []
        if args.exclude_fts:
            dropped = drop_rebuildable_indexes(raw)
        copy_check = quick_check(raw)
        if copy_check != "ok":
            raise BackupError(f"copy quick_check failed: {copy_check}")
        messages = count_messages(raw)
        raw_size = raw.stat().st_size

        try:
            subprocess.run(
                ["zstd", "-q", "-f", "-3", "-T0", "-o", str(tmp_archive), str(raw)],
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError) as exc:
            raise BackupError(f"zstd failed: {exc}") from exc

        os.replace(tmp_archive, archive)
        raw.unlink(missing_ok=True)

        manifest = {
            "source": str(src),
            "archive": archive.name,
            "sha256": _sha256(archive),
            "source_bytes": size,
            "raw_bytes": raw_size,
            "archive_bytes": archive.stat().st_size,
            "messages": messages,
            "quick_check": copy_check,
            "fts_excluded": bool(args.exclude_fts),
            "dropped_objects": dropped,
            "created_at": datetime.now(tz=timezone.utc).isoformat(),
        }
        manifest_path = dest / f"{stem}.json"
        tmp_manifest = dest / f".{stem}.tmp.json"
        tmp_manifest.write_text(json.dumps(manifest, indent=2) + "\n")
        os.replace(tmp_manifest, manifest_path)

        removed = prune(dest, args.keep_daily, args.keep_weekly, args.max_bytes)
        return {
            "ok": True,
            "archive": str(archive),
            "archive_bytes": manifest["archive_bytes"],
            "messages": messages,
            "pruned": removed,
        }
    finally:
        # Remove the raw copy AND its SQLite sidecars. The online backup opens
        # `raw` in WAL mode, so deleting only `raw` left `.tmp.db-shm`/`-wal`
        # behind in the archive directory on every run.
        for suffix in ("", "-wal", "-shm"):
            Path(str(raw) + suffix).unlink(missing_ok=True)
        tmp_archive.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", required=True, help="source state.db path")
    p.add_argument("--dest", required=True, help="archive directory")
    p.add_argument("--exclude-fts", action="store_true", default=False,
                   help="drop rebuildable FTS/trigram tables from the copy")
    p.add_argument("--keep-daily", type=int, default=7)
    p.add_argument("--keep-weekly", type=int, default=4)
    p.add_argument("--max-bytes", type=int, default=8 * 1024**3)
    p.add_argument("--min-free-gb", type=float, default=25.0)
    p.add_argument("--require-mount", action="store_true", default=False)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--json", action="store_true", default=False)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = run(args)
        code = 0
    except GateError as exc:
        result, code = {"ok": False, "skipped": True, "reason": str(exc)}, 2
    except (BackupError, OSError, sqlite3.Error, TimeoutError) as exc:
        result, code = {"ok": False, "reason": str(exc)}, 4
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(json.dumps(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
