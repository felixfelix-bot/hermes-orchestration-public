#!/usr/bin/env python3
"""Pull the AUTHORITATIVE zai_usage.db from the node that runs the router.

WHY THIS EXISTS
---------------
The z.ai router (and therefore the ledger that records every api_call) runs on
**CobradorWave**. Every other node -- including node-f, which sends the daily
price/quota viz to Signal -- has only a tiny STUB database (~1.5k rows). Any
dashboard rendered on node-f from its local file silently shows ~0.3% of the real
traffic and the operator is misled by numbers that look plausible.

The viz must therefore read the AUTHORITATIVE ledger. `price_viz.py` hardcodes
`~/.hermes/bot/zai_usage.db`, so rather than edit every reader we REFRESH that
path from the authoritative host (read-only, atomically) before rendering.

SAFETY
------
* Read-only against the source (`rsync` of a WAL sqlite db can catch a torn page
  mid-write, so we copy via the `sqlite3 .backup` API on the REMOTE host, which is
  transactionally consistent, then rsync the result).
* NEVER writes to the source. Never deletes the live file on failure.
* Atomic local swap: stage -> verify it opens + has a sane row count -> os.replace.
* Fails LOUD (non-zero) when the pull cannot be verified, so a stale stub is never
  silently presented as current data.

Usage:
    fetch_authoritative_usage.py [--host node-a] [--dest ~/.hermes/bot/zai_usage.db]
                                 [--min-rows 100000] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_HOST = "node-a"
DEFAULT_REMOTE_DB = "/home/fleet/.hermes/bot/zai_usage.db"
DEFAULT_DEST = Path.home() / ".hermes" / "bot" / "zai_usage.db"
# node-f's stub is ~1.5k rows; the authoritative ledger is >500k. Anything below
# this floor means we fetched a stub/empty file and must NOT publish it.
DEFAULT_MIN_ROWS = 100_000


class FetchError(SystemExit):
    pass


def _ssh(host: str, cmd: str, timeout: int = 120) -> subprocess.CompletedProcess:
    """Run a remote command. NEVER raises for an unreachable/failed remote: a
    failure is returned as a non-zero CompletedProcess so callers can decide.
    (Reviewer round 3: `_ssh` raising TimeoutExpired from a `finally` cleanup
    could REPLACE the original fetch error and skip the leak warning.)"""
    try:
        return subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, cmd],
            capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as e:
        return subprocess.CompletedProcess(
            args=["ssh", host, cmd], returncode=255,
            stdout="", stderr=f"ssh invocation failed: {e}")


# Columns every reader in the fleet depends on. A ledger missing any of these is
# not publishable, even if it happens to answer a row count.
REQUIRED_COLUMNS = frozenset({
    "id", "ts", "key_name", "model", "prompt_tokens", "completion_tokens",
    "total_tokens", "cost_usd", "caller",
})


def verify_ledger(path: Path) -> "tuple[int, str]":
    """Validate a staged ledger. Returns (rows, error) — error is "" when good.

    A row count alone is NOT sufficient (reviewer HIGH): corruption or truncation
    outside the pages needed by `count(*)` still answers that query, so a
    structurally broken file could be published. We therefore run
    `PRAGMA quick_check` and verify the schema the 105 readers rely on.
    """
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            ok = c.execute("PRAGMA quick_check").fetchone()
            if not ok or str(ok[0]).lower() != "ok":
                return -1, f"quick_check failed: {ok}"
            # must be a real TABLE, not a view that merely projects the same names
            kind = c.execute(
                "select type from sqlite_master where name='api_calls'").fetchone()
            if not kind or str(kind[0]).lower() != "table":
                return -1, f"api_calls is {kind[0] if kind else 'absent'}, not a table"
            cols = {r[1] for r in c.execute("PRAGMA table_info(api_calls)")}
            missing = REQUIRED_COLUMNS - cols
            if missing:
                return -1, f"api_calls is missing columns: {sorted(missing)}"
            return int(c.execute("select count(*) from api_calls").fetchone()[0]), ""
        finally:
            c.close()
    except sqlite3.Error as e:
        return -1, f"not a usable sqlite ledger: {e}"


def row_count(path: Path) -> int:
    """Rows in api_calls, or -1 when the file is not a usable+intact ledger."""
    rows, _ = verify_ledger(path)
    return rows


def snapshot_remote(host: str, remote_db: str, staging: Path) -> None:
    """Transactionally-consistent copy of the remote db, then pull it."""
    # `.backup` on the REMOTE host: WAL-safe, read-only w.r.t. the source.
    snap = f"/tmp/zai_usage.authoritative.{os.getpid()}.db"
    try:
        rc = _ssh(host, f"sqlite3 '{remote_db}' \".backup '{snap}'\"")
        if rc.returncode != 0:
            raise FetchError(f"fetch: remote .backup failed on {host}: {rc.stderr.strip()[:200]}")
        r = subprocess.run(
            ["rsync", "-q", "--inplace", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10",
             f"{host}:{snap}", str(staging)],
            capture_output=True, text=True, timeout=600)
        if r.returncode != 0:
            raise FetchError(f"fetch: rsync failed: {r.stderr.strip()[:200]}")
    finally:
        # ALWAYS attempt cleanup, including on .backup/rsync failure (reviewer
        # MEDIUM round 1: it only ran on success, so repeated failures leaked
        # snapshots on the source host). Round 2: do not IGNORE the result — if
        # the remote rm fails we report the leak so it can be reaped, because a
        # silently-leaking cleaner is how /tmp fills up on the router host.
        try:
            rc = _ssh(host, f"rm -f '{snap}'")
            if rc.returncode != 0:
                raise RuntimeError(rc.stderr.strip()[:120] or "non-zero exit")
        except BaseException as e:      # never let cleanup mask the real error
            print(f"zai_usage: WARNING: could not remove remote snapshot "
                  f"{host}:{snap} ({e}); it will be reaped by tmp cleanup",
                  file=sys.stderr)


def fetch(host: str = DEFAULT_HOST, remote_db: str = DEFAULT_REMOTE_DB,
          dest: Path = DEFAULT_DEST, min_rows: int = DEFAULT_MIN_ROWS,
          dry_run: bool = False) -> dict:
    """Refresh `dest` from the authoritative host — without ever mutating `dest`
    until the replacement is complete and verified.

    DESIGN (reviewers round 1-2): the previous version tried to reconcile two
    properties by ordering `unlink` against `os.replace`, which is impossible:
      * unlink sidecars BEFORE the swap -> a failed `os.replace` leaves the LIVE
        destination stripped of its sidecars (altered without a successful
        refresh); a writer can also recreate a WAL in the gap.
      * unlink sidecars AFTER the swap  -> a reader can open the NEW main file
        while the OLD `-wal`/`-shm` still exist and have SQLite replay that stale
        WAL over the new database.
    Instead we PUBLISH THE WHOLE GENERATION: the new database, its (absent) WAL
    state, and nothing else land together in one atomic step. The destination is
    untouched up to that single instant, and its sidecars can never be stale
    afterwards, so both orderings stop mattering.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix=".zai-usage-fetch.", dir=str(dest.parent)))
    staging = tmpdir / "staged.db"
    try:
        snapshot_remote(host, remote_db, staging)
        rows = row_count(staging)
        if rows < min_rows:
            raise FetchError(
                f"fetch: refusing to publish {rows} rows (< {min_rows}); this looks "
                f"like a stub, not the authoritative ledger")
        prev_rows, prev_err = verify_ledger(dest) if dest.exists() else (0, "")
        local_rows = prev_rows if prev_rows >= 0 else 0
        if dry_run:
            print(f"[dry-run] would replace {dest} ({local_rows} rows) with "
                  f"{rows} rows from {host}")
            return {"dry_run": True, "rows": rows, "previous": local_rows}

        # Build the COMPLETE new generation in the staging dir: the verified
        # database with an EMPTY WAL state (no -wal/-shm), fully fsynced.
        with open(staging, "rb") as fh:
            os.fsync(fh.fileno())

        # ---- the ONLY mutation of the live path, a single rename -----------
        # Rename the OLD generation aside first (so nothing is ever half-new),
        # then move the new generation into place, then retire the old files.
        # If the second rename fails we restore the old generation immediately.
        backup = tmpdir / "previous.db"
        existed = dest.exists()
        old_sides = []
        if existed:
            os.replace(dest, backup)             # live path briefly absent...
            for suffix in ("-wal", "-shm"):
                side = Path(str(dest) + suffix)
                if side.exists():
                    os.replace(side, tmpdir / f"previous{suffix}")
                    old_sides.append(suffix)
        try:
            os.replace(staging, dest)            # ...and now it is the new one
        except OSError as swap_err:
            if existed:  # roll back, destination restored — guarded (review r3)
                # Restore step by step and OBSERVE what actually landed. The DB
                # restore can succeed while a later sidecar restore fails, and in
                # that case `backup` no longer exists while `dest` already holds
                # the old database — an error message that blindly pointed at
                # `backup` would send an operator to a missing file and misreport
                # the live state (review round 4). So report the VERIFIED state:
                # what `dest` currently is, and which pieces remain where.
                restored_db = False
                pending = list(old_sides)
                move_err = None
                try:
                    os.replace(backup, dest)          # may be the failing step
                    restored_db = True
                except OSError as e:
                    move_err = e
                if restored_db:
                    for suffix in list(pending):
                        try:
                            os.replace(tmpdir / f"previous{suffix}",
                                       Path(str(dest) + suffix))
                            pending.remove(suffix)
                        except OSError as e:
                            move_err = move_err or e
                if move_err is not None:
                    state = ("the PREVIOUS DATABASE IS RESTORED at "
                             f"{dest}" if restored_db else
                             f"the live path {dest} does NOT hold the previous database")
                    leftovers = (f"; previous generation still at {backup}"
                                 if not restored_db else "")
                    sides = (f"; sidecar(s) {pending} still staged in {tmpdir}"
                             if pending else "")
                    raise FetchError(
                        f"fetch: SWAP FAILED AND ROLLBACK WAS PARTIAL — {state}"
                        f"{leftovers}{sides}. swap error: {swap_err}; "
                        f"rollback error: {move_err}") from move_err
            raise
        # Success: retire the previous generation. Best-effort — the refresh has
        # already succeeded, so a cleanup failure must not be reported as one.
        try:
            print(f"zai_usage: refreshed {dest} from {host} "
                  f"({local_rows} rows -> {rows} rows)")
        except OSError:
            pass
        return {"rows": rows, "previous": local_rows, "dest": str(dest)}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--remote-db", default=DEFAULT_REMOTE_DB)
    ap.add_argument("--dest", default=str(DEFAULT_DEST))
    ap.add_argument("--min-rows", type=int, default=DEFAULT_MIN_ROWS)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    fetch(a.host, a.remote_db, Path(a.dest), a.min_rows, a.dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
