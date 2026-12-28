#!/usr/bin/env python3
"""state_db_health.py — bounded integrity probe for profile state.db files.

Canonical detector for the 2026-09-28 state.db-corruption incident. Absorbs the
*integrity* half of `scripts/engine/db_health_check.py` (that script keeps its
nightly compaction role) but runs on a fast timer (15 min) instead of nightly,
and never mutates a live database.

Design:
  * A live database is probed with a read-only, bounded `PRAGMA quick_check` via
    URI `mode=ro`. This takes no write lock, creates no WAL/journal sidecars,
    and avoids the full-file SQLite backup copy that was holding shared locks on
    large databases for tens of seconds and starving the gateway writer.
  * Every budget is derived from the store's SIZE via a measured cost per MiB
    (`PROBE_SECONDS_PER_MB`), not from fixed constants: `max(45 s, k × MiB)` per
    DB, capped at `SNAPSHOT_TIMEOUT_S`, with the tick budget and the size-skip
    threshold derived from the same k. Fixed 10/45/300 s budgets sized for a
    220 MB store made every store >= ~1 GB structurally unclassifiable
    (t_495b797b: 306 s walk truncated at 45 s, then a 256 MiB skip substituted
    'unknown' for a verdict on a healthy 3.09 GB store).
  * A timeout is reported as `unknown` (never `ok`, never `corrupted`), so a
    busy large DB cannot be mistaken for damage — and cannot be passed off as
    healthy either.
  * `unknown` is LOUD: a store unclassifiable `UNKNOWN_ALERT_STREAK` ticks in a
    row pages the operator and surfaces as `degraded` in `probe_state_db()`,
    instead of sitting silently in the JSON forever.
  * Large stores are re-walked once per `large_recheck_s`; between walks the
    last real verdict is reported with `via: cached` and its age. Only `ok` is
    cached — a `corrupted` verdict is re-confirmed every tick.
  * Writes one machine-readable result to `$HERMES_HOME/bot/state_db_health.json`;
    `fleet_component_health.probe_state_db()` reads it (cheap) and the component
    guard maps a `down` state_db to the `repair-state-db` verb.

Usage:
  state_db_health.py                 # probe all profiles, write state
  state_db_health.py --json          # also print the result
  state_db_health.py --profile manager
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
PROFILES_DIR = HERMES / "profiles"
STATE = BOT / "state_db_health.json"

SNAPSHOT_THRESHOLD_BYTES = int(
    os.environ.get("STATE_DB_SNAPSHOT_THRESHOLD_BYTES", 100 * 1024 * 1024))
# Floor for every per-DB hang guard. A store under a few hundred MB finishes a
# quick_check in single-digit seconds, so this is pure headroom, not a budget.
MIN_TIMEOUT_S = int(os.environ.get("STATE_DB_LIVE_TIMEOUT_S", 45))
# Legacy alias: the floor above was called LIVE_TIMEOUT_S when every probe used
# one fixed timeout. Kept as a name so out-of-tree callers keep importing.
LIVE_TIMEOUT_S = MIN_TIMEOUT_S
# Operative ceiling for a store at/above SNAPSHOT_THRESHOLD_BYTES (t_495b797b).
# A multi-GB quick_check is a legitimate multi-minute walk: measured 122 s at
# 3.09 GB (41% CPU) and 306 s at 1.45 GB (11% CPU — that box was thrashing
# swap). The old fixed 45 s child timeout truncated every such walk and reported
# 'unknown' by construction, so a genuinely corrupt large store could never reach
# the snapshot-confirmed 'corrupted' verdict that quarantine+rebuild requires.
#
# 900, not the 600 the card proposed: 600 was sized against the 1.45 GB
# artifact, but the largest store on this fleet is now 3.09 GB and the worst
# measured rate is 0.206 s/MB (the swapping case), i.e. 3.09 GB needs ~620 s.
# A 600 s bound would be truncated by construction for exactly the store this
# card is about. 900 s still bounds one tick: a large store is re-walked at most
# once per LARGE_RECHECK_S, and the timer interval is 900 s, so the worst case
# is one continuous hour-cycle with the walk occupying most of one tick.
SNAPSHOT_TIMEOUT_S = int(os.environ.get("STATE_DB_SNAPSHOT_TIMEOUT_S", 900))
PROBE_MAX_AGE_S = int(os.environ.get("STATE_DB_PROBE_MAX_AGE_S", 3600))
# Cost model for a full `PRAGMA quick_check` walk: seconds of wall time per MiB
# of store. This is the k in `max(MIN_TIMEOUT_S, k * size_mb)` and the single
# sizing input for the per-DB timeout, the tick budget and the skip threshold.
#
# Measured with `sqlite3 -readonly file:<db>?mode=ro "PRAGMA quick_check;"` (the
# guard's own path):
#   node-f 2026-10-26, warm-ish page cache, 41% CPU:
#     manager         2947 MiB -> 169.3 s  (0.057 s/MB)
#     worker-heavy     181 MiB ->   4.5 s  (0.025 s/MB)
#     worker-reviewer-glm 84 MiB -> 1.8 s  (0.021 s/MB)
#   node-f 3.09 GB immutable snapshot, warm: 122.1 s (0.041 s/MB)
#   CobradorWave 2026-10-10, SWAPPING (11% CPU): 1484 MiB -> 305.9 s
#                                              (0.206 s/MB)
# The spread is ~10x, so k must be the WORST plausible rate, not the best:
# under-estimating k re-creates the truncation this card is about, while
# over-estimating only spends budget headroom that is already bounded. 0.25 is
# ~1.2x the worst measured point (the swap-thrashing box) and keeps every
# currently-known store inside one budget.
PROBE_SECONDS_PER_MB = float(os.environ.get("STATE_DB_SECONDS_PER_MB", 0.25))
# Hard ceiling on the whole probe. With budgets derived from k this is no longer
# the sizing authority (each store's timeout is); it is the wall-clock cap for a
# pathological tick. It must be >= probe_max_timeout_s or the budget check would
# skip the very store the timeout was widened for.
TOTAL_BUDGET_S = int(os.environ.get("STATE_DB_PROBE_BUDGET_S", 900))
# Legacy alias, superseded by probe_timeout_s(size) — a single fixed per-DB
# timeout cannot cover both a 13 MB and a 3 GB store.
PER_DB_TIMEOUT_S = MIN_TIMEOUT_S
# Re-probe interval for a store at/above SNAPSHOT_THRESHOLD_BYTES. Probing a
# 3 GB store every 15-min tick would burn ~25% of the node's I/O forever (the
# exact waste the old 256 MiB size-skip existed to avoid) — but a skip reports
# 'unknown', which is a blindness, not a saving. Instead the last *successful*
# verdict is reused for this long (default: hourly, matching the snapshot
# recovery point) and clearly marked `via: cached`. Timeouts/errors are never
# cached.
LARGE_RECHECK_S = int(os.environ.get("STATE_DB_LARGE_RECHECK_S", 3600))
# Consecutive unclassifiable ticks before the operator is paged. 3 ticks at the
# 15-min guard cadence = 45 min of blindness, which is the point at which a
# silent 'unknown' becomes an incident rather than a hiccup.
UNKNOWN_ALERT_STREAK = int(os.environ.get("STATE_DB_UNKNOWN_ALERT_STREAK", 3))
# Operator page for an unclassifiable store (see _notify_operator): a fleet-wide
# topic so the guard's pages group with the other state.db alerts, and a 6-hour
# cooldown because a permanently unclassifiable large store is a standing
# condition — one page per shift is enough to get it fixed.
ALERT_TOPIC = os.environ.get("STATE_DB_ALERT_TOPIC", "state-db-unclassifiable")
ALERT_COOLDOWN_S = int(os.environ.get("STATE_DB_ALERT_COOLDOWN_S", 6 * 3600))
# A store whose estimated walk cannot fit in the tick budget is still skipped
# (it would guarantee an 'unknown'), but the skip is now derived from k and the
# budget instead of a hard-coded 256 MiB, and it counts toward the unknown
# streak so it cannot sit silently in the JSON.
# A hard per-DB timeout SIGKILLs the child, so its own cleanup cannot run. The
# parent therefore owns the snapshot temp path (passed via --tmp) and sweeps any
# leftover `.state_db_health-*` older than this many seconds. Without this the
# 2026-10 state-db incident leaked ~120 GiB of multi-GB snapshots on node-b.
STALE_TEMP_MAX_AGE_S = int(os.environ.get("STATE_DB_STALE_TEMP_MAX_AGE_S", 900))

POLICY = BOT / "state_db_guard.json"
# Long-lived profiles worth the per-tick quick_check scan by default. A node's
# per-task worktree profiles number in the dozens; scanning them every 15 min is
# pure waste (a full quick_check of the 220 MB manager alone is ~14 s). Operators
# widen this via probe_profiles in state_db_guard.json.
DEFAULT_PROBE_PROFILES = ["manager", "worker-admin", "worker-base", "worker-heavy",
                          "worker-reviewer"]


def _ts() -> float:
    return time.time()


def _iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def selected(patterns: list[str], name: str) -> bool:
    """True if *name* matches the probe scope. Empty patterns = everything."""
    if not patterns:
        return True
    if name == "default":
        return True
    return any(p and p in name for p in patterns)


def _policy() -> dict:
    try:
        return json.loads(POLICY.read_text())
    except Exception:
        return {}


def _read_json(p: Path, default):
    """Best-effort JSON read; a missing/corrupt file is never an error here."""
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


# ---------------------------------------------------------------------------
# cost model: the probe budget is a function of the ARTIFACT, not a constant
# (t_495b797b — a fixed 10/45/300 s sizing could not classify any store >= ~1 GB)
# ---------------------------------------------------------------------------

def probe_estimate_s(size_bytes: int, policy: dict | None = None) -> float:
    """Estimated wall time for a full ``quick_check`` of this store (k × MiB)."""
    if size_bytes <= 0:
        return 0.0
    k = float((policy or {}).get("probe_seconds_per_mb", PROBE_SECONDS_PER_MB))
    return (size_bytes / 1048576.0) * k


def probe_timeout_s(size_bytes: int, policy: dict | None = None) -> int:
    """Per-DB hang guard for a store of this size: ``max(floor, k × size_mb)``.

    The floor covers small stores (and startup jitter); the size term is what
    makes a multi-GB walk completable instead of a guaranteed timeout. The
    ceiling is SNAPSHOT_TIMEOUT_S — the operative bound for any store at or
    above SNAPSHOT_THRESHOLD_BYTES — so a store whose own estimate exceeds the
    guard's wall-clock ceiling is reported honestly rather than probed twice.

    A timeout is still 'unknown', never 'ok' and never 'corrupted': the
    classification contract does not weaken, it just stops being decided by an
    assumption about store size from 2026-09.
    """
    policy = policy or {}
    floor = int(policy.get("probe_min_timeout_s", MIN_TIMEOUT_S))
    ceiling = int(policy.get("probe_max_timeout_s", SNAPSHOT_TIMEOUT_S))
    ceiling = max(ceiling, floor)
    return int(min(max(floor, math.ceil(probe_estimate_s(size_bytes, policy))), ceiling))


def probe_budget_s(policy: dict | None = None) -> int:
    """Wall-clock cap for one tick (per-DB timeouts are the real sizing)."""
    return int((policy or {}).get("probe_budget_s", TOTAL_BUDGET_S))


def probe_skip_above_bytes(policy: dict | None = None) -> int:
    """Largest store worth probing inside one tick's budget (0 = no skip).

    Derived from the budget and the measured cost per MiB, so it tracks the
    artifact: with the old hard-coded 256 MiB a healthy 3 GB store was skipped
    outright ('unknown' by construction), which is the blindness this card
    exists to remove. An explicit ``probe_skip_above_bytes`` in the guard policy
    still wins, for a node that must cap probe I/O for another reason.
    """
    policy = policy or {}
    explicit = policy.get("probe_skip_above_bytes")
    if explicit is not None:
        return int(explicit)
    k = float(policy.get("probe_seconds_per_mb", PROBE_SECONDS_PER_MB))
    if k <= 0:
        return 0
    return int((probe_budget_s(policy) / k) * 1024 * 1024)


def find_state_dbs(
    profile: str | None = None, patterns: list[str] | None = None
) -> list[tuple[str, Path]]:
    """Return (profile, path) for the default DB and matching profile DBs.

    ``profile`` is a single substring filter (CLI); ``patterns`` scopes the
    multi-profile scan (policy). ``None`` uses DEFAULT_PROBE_PROFILES.
    """
    out: list[tuple[str, Path]] = []
    default = HERMES / "state.db"
    if default.is_file():
        out.append(("default", default))
    if PROFILES_DIR.is_dir():
        for sub in sorted(PROFILES_DIR.iterdir()):
            db = sub / "state.db"
            if sub.is_dir() and db.is_file():
                out.append((sub.name, db))
    if profile:
        return [pair for pair in out if profile in pair[0]]
    pats = DEFAULT_PROBE_PROFILES if patterns is None else patterns
    return [pair for pair in out if selected(pats, pair[0])]


def check_conn(conn: sqlite3.Connection, timeout_s: int) -> tuple[str, str]:
    """Run quick_check with a hang guard. Returns (verdict, detail).

    verdict is one of ``ok`` / ``corrupted`` / ``unknown`` (timeout only).
    """
    deadline = time.monotonic() + max(1, timeout_s)

    def _progress() -> int:
        return 1 if time.monotonic() > deadline else 0

    try:
        conn.set_progress_handler(_progress, 1000)
    except Exception:  # pragma: no cover - exotic builds
        pass
    try:
        rows = [str(r[0]) for r in conn.execute("PRAGMA quick_check;")]
    except sqlite3.OperationalError as exc:
        if "interrupt" in str(exc).lower():
            return "unknown", f"quick_check timeout after {timeout_s}s"
        return "corrupted", f"sqlite error: {exc}"
    except sqlite3.DatabaseError as exc:
        return "corrupted", f"sqlite error: {exc}"
    finally:
        try:
            conn.set_progress_handler(None, 0)
        except Exception:  # pragma: no cover
            pass
    return verdict_from_rows(rows)


def check_conn_ro(path: Path, timeout_s: int = LIVE_TIMEOUT_S) -> tuple[str, str]:
    """Bounded read-only quick_check on a live database.

    Opens via URI ``mode=ro`` so the probe cannot accidentally write, migrate,
    or create WAL sidecars. A short busy timeout plus a Python-level progress
    handler bound the wait when a gateway writer holds the database.
    """
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                               timeout=max(1.0, min(timeout_s / 3.0, 10.0)))
    except sqlite3.Error as exc:
        return "corrupted", f"open failed: {exc}"
    try:
        return check_conn(conn, timeout_s)
    finally:
        conn.close()


def verdict_from_rows(rows: list[str]) -> tuple[str, str]:
    """Pure classifier for quick_check output (unit-testable)."""
    if rows == ["ok"]:
        return "ok", "quick_check ok"
    return "corrupted", "; ".join(rows[:5]) or "quick_check returned no rows"


def _sweep_stale_temp(directory: Path, age_s: int = STALE_TEMP_MAX_AGE_S) -> int:
    """Remove orphaned `.state_db_health-*` snapshots older than ``age_s``.

    A SIGKILLed per-DB child cannot clean up after itself, so its multi-GB
    snapshot temp files linger. Sweeping here bounds the leak. Returns the count
    removed (best-effort; never raises).
    """
    removed = 0
    cutoff = time.time() - age_s
    try:
        for leftover in directory.glob(".state_db_health-*"):
            try:
                if leftover.stat().st_mtime < cutoff:
                    leftover.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
    except OSError:
        pass
    return removed


def classify_db(path: Path, threshold: int | None = None,
                tmp_path: Path | None = None, policy: dict | None = None,
                size_bytes: int | None = None, timeout_s: int | None = None) -> dict:
    """Classify one state.db without mutating it. Returns a result dict.

    The hang guard is derived from the store's own size (``probe_timeout_s``):
    a fixed timeout is what made every store >= ~1 GB unclassifiable. The probe
    itself is unchanged — read-only, no snapshot copy, no write lock.
    """
    policy = policy or {}
    try:
        size = path.stat().st_size if size_bytes is None else size_bytes
    except OSError as exc:
        return {"profile": path.parent.name, "path": str(path), "verdict": "unknown",
                "via": "stat", "size": 0, "detail": f"stat failed: {exc}"}
    # Always use the read-only bounded quick_check. The old snapshot path copied
    # the entire file via the SQLite backup API and held a shared lock for tens
    # of seconds on 300-600 MB databases, starving the gateway writer and
    # causing session persistence failures in background workers.
    if timeout_s is None:
        timeout_s = probe_timeout_s(size, policy)
    taken = time.monotonic()
    verdict, detail = check_conn_ro(path, timeout_s)
    elapsed = round(time.monotonic() - taken, 1)
    return {"profile": path.parent.name, "path": str(path), "verdict": verdict,
            "via": "ro_quick_check", "size": size, "detail": detail,
            "timeout_s": timeout_s, "elapsed_s": elapsed}


def _create_private_file(path: Path, mode: int = 0o600) -> None:
    """Create (or tighten) *path* owner-only before SQLite can create it at the umask.

    ``sqlite3.connect()`` creates a missing database with the process umask, which
    is 0644 under the common 0022 umask. Every store this module writes is a copy
    of a ``state.db`` — session text, tool output, and whatever credentials leaked
    into a turn — so the mode has to be a property of the FILE, not of wherever it
    lands. Measured on CobradorWave (t_8649ad30): 111 stores at 0644 totalling
    11.62 GB, two of them under 0775 parents and readable by the second human
    account on the box (``sudo -u fleet-admin test -r`` -> rc=0). A 0600 file
    stays private through an offload to a 0775 dir; a 0644 one is exposed the
    instant it lands there. Parent-dir containment is what failed.

    Mirrors ``hermes_cli/backup.py::_safe_copy_db`` and
    ``hermes_state._secure_state_db_files`` on the runtime side. Idempotent: an
    existing file is chmod'd down too. O_NOFOLLOW refuses a planted symlink.
    """
    if os.name == "nt":  # pragma: no cover - POSIX-only hardening
        return
    flags = os.O_WRONLY | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    # The mode passed to os.open is filtered through the umask, so it alone
    # cannot pin 0600 under a permissive umask; fchmod on the returned fd is
    # unconditional. Fd-scoped (not chmod-by-path) so it cannot follow a
    # symlink swapped in between open and chmod.
    fd = os.open(str(path), flags, mode)
    try:
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _assert_private_mode(path: Path, mode: int = 0o600) -> None:
    """Fail closed when *path* is not exactly owner-only after being written."""
    if os.name == "nt":  # pragma: no cover - POSIX-only hardening
        return
    actual = stat.S_IMODE(os.stat(str(path)).st_mode)
    if actual != mode:
        raise PermissionError(
            f"transcript store {path} landed mode {actual:04o}, expected {mode:04o}")


def snapshot_db(src: Path, dst: Path, timeout_s: int | None = None) -> None:
    """Consistent copy via the SQLite backup API (WAL-safe, no checkpoint).

    The destination inode is created 0600 *before* SQLite opens it, so a copy of a
    transcript store is never world-readable regardless of the process umask or of
    how permissive the directory it lands in happens to be (CRED-H6).

    With ``timeout_s`` the copy aborts (raising TimeoutError) once the deadline
    passes, so a busy/large source can't wedge the caller indefinitely.
    """
    deadline = (time.monotonic() + timeout_s) if timeout_s else None
    _create_private_file(dst)
    src_conn = sqlite3.connect(str(src), timeout=30)
    try:
        dst_conn = sqlite3.connect(str(dst), timeout=30)
        try:
            def _progress(status, remaining, total):  # noqa: ANN001
                if deadline and time.monotonic() > deadline:
                    return 0
                return remaining

            src_conn.backup(dst_conn, progress=_progress, sleep=0.05)
            if deadline and time.monotonic() > deadline:
                raise TimeoutError(f"snapshot exceeded {timeout_s}s")
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    # WAL setup creates -wal/-shm sidecars through the umask; normalize them and
    # then fail closed rather than reporting a store we cannot vouch for.
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(dst) + suffix)
        if candidate.exists():
            _create_private_file(candidate)
    _assert_private_mode(dst)


def _classify_isolated(path: Path, size_bytes: int | None = None,
                       policy: dict | None = None) -> dict:
    """Classify one DB in a child process with a size-derived hard timeout.

    A wedged SQLite C call (a busy/locked source, a filesystem that stops
    answering) can't be interrupted by a Python-level deadline, so the per-DB
    check runs out-of-process and is killed at ``probe_timeout_s(size)`` — NOT at
    a fixed 45 s, which truncated every multi-GB walk (t_495b797b).
    Failure/timeout yields 'unknown', never 'corrupted' and never 'ok'.
    """
    policy = policy or {}
    try:
        size = path.stat().st_size if size_bytes is None else size_bytes
    except OSError:
        size = 0
    timeout_s = probe_timeout_s(size, policy)
    tmp = path.parent / f".state_db_health-{os.getpid()}-{int(_ts())}"
    try:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--check-one", str(path),
             "--tmp", str(tmp), "--timeout", str(timeout_s)],
            capture_output=True, text=True, timeout=timeout_s)
        out = (proc.stdout or "").strip().splitlines()
        if proc.returncode == 0 and out:
            return json.loads(out[-1])
        return {"profile": path.parent.name, "path": str(path), "verdict": "unknown",
                "via": "child", "size": size,
                "detail": f"child rc={proc.returncode}: {(proc.stderr or '').strip()[:200]}"}
    except subprocess.TimeoutExpired:
        return {"profile": path.parent.name, "path": str(path), "verdict": "unknown",
                "via": "child", "size": size,
                "detail": f"child timeout after {timeout_s}s"}
    except Exception as exc:  # noqa: BLE001
        return {"profile": path.parent.name, "path": str(path), "verdict": "unknown",
                "via": "child", "size": size, "detail": f"child error: {exc}"}
    finally:
        # The child owns its own cleanup, but a hard timeout SIGKILLs it — so the
        # parent removes the snapshot it named, and sweeps older orphans too.
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(tmp) + suffix).unlink(missing_ok=True)
            except OSError:
                pass
        _sweep_stale_temp(path.parent)


def _cached_verdict(name: str, path: Path, size: int, prev: dict,
                    policy: dict, now: float) -> dict | None:
    """Reuse a recent *ok* verdict for a large store instead of re-walking it.

    A multi-GB quick_check is a minutes-long full B-tree read, so doing it every
    15-min tick would burn a quarter of the node's I/O forever — exactly the
    waste the old 256 MiB size-skip tried to avoid, except the skip bought the
    waste back as permanent blindness. The honest trade: verify a large store
    fully once per ``large_recheck_s`` and, between walks, report the *last real
    verdict* with ``via: cached`` and its age, so nobody mistakes a cache hit for
    a fresh probe.

    Only ``ok`` is ever cached. ``corrupted`` is re-confirmed on every tick (it
    drives quarantine/rebuild), ``unknown`` never is (that is the bug), and a
    store that shrank relative to the cached entry was replaced/rebuilt, so its
    cached verdict no longer describes it.
    """
    recheck = int(policy.get("large_recheck_s", LARGE_RECHECK_S))
    threshold = int(policy.get("snapshot_threshold_bytes", SNAPSHOT_THRESHOLD_BYTES))
    if recheck <= 0 or size < threshold:
        return None
    for d in (prev.get("dbs") or []):
        if not isinstance(d, dict) or d.get("profile") != name:
            continue
        if d.get("verdict") != "ok" or d.get("via") not in ("ro_quick_check", "cached"):
            continue
        try:
            age = now - float(d.get("checked_ts") or 0)
        except (TypeError, ValueError):
            continue
        if age < 0 or age >= recheck:
            continue
        if int(d.get("size") or 0) > size:
            continue
        out = {k: v for k, v in d.items() if k in
               ("profile", "path", "verdict", "checked_ts", "checked_iso", "elapsed_s",
                "timeout_s", "size")}
        out.update({
            "path": str(path), "size": size, "via": "cached",
            "age_s": round(age, 1),
            "detail": (f"cached ok from {round(age)}s ago "
                       f"(walk {d.get('elapsed_s')}s); re-walk every {recheck}s"),
        })
        return out
    return None


def _operator_alert_path() -> Path | None:
    """Locate ``operator_alert.py`` for a page that must never silently no-op.

    In the repo it is a sibling of this script (``scripts/fleet/``); a node
    installed without it, or a copy run from ``~/.hermes/bot``, would otherwise
    degrade every page to 'unavailable' — the exact failure mode behind the
    2026-10-20 manager-profile alert outage.
    """
    here = Path(__file__).resolve().parent
    for cand in (here / "operator_alert.py",
                 HERMES / "scripts" / "operator_alert.py",
                 HERMES / "profiles" / "manager" / "scripts" / "operator_alert.py",
                 HERMES / "bot" / "operator_alert.py"):
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _notify_operator(text: str, topic: str = ALERT_TOPIC,
                     cooldown_s: int | None = None) -> str:
    """Page the operator about a store that cannot be classified. Never raises.
    Reuses ``operator_alert.py`` (rate-limited, missing-channel = no-op) so the
    page lands on the same channel as every other fleet alert. Returns the
    sink's own verdict string for the health JSON: 'posted' / 'suppressed' /
    'unconfigured' / 'unavailable' / 'failed'.
    """
    alert = _operator_alert_path()
    if alert is None:
        return "unavailable"
    cd = ALERT_COOLDOWN_S if cooldown_s is None else cooldown_s
    try:
        r = subprocess.run(
            [sys.executable, str(alert), "--topic", topic, "--text", text[:900],
             "--cooldown", str(cd), "--json"],
            capture_output=True, text=True, timeout=90)
        body = (r.stdout or "").strip()
        if body:
            try:
                return str(json.loads(body).get("result") or body[:60])
            except json.JSONDecodeError:
                return body[:60]
        return f"failed(rc={r.returncode})"
    except Exception:  # noqa: BLE001
        return "failed"


def run(profile: str | None = None, alert=None, now: float | None = None) -> dict:
    """Probe every in-scope state.db. Returns (and writes) the health result.

    ``alert`` is injectable so tests can assert the page fires without posting.
    """
    policy = _policy()
    alert = alert or _notify_operator
    now = _ts() if now is None else now
    streak_limit = int(policy.get("unknown_alert_streak", UNKNOWN_ALERT_STREAK))
    alert_topic = str(policy.get("unknown_alert_topic", ALERT_TOPIC))
    alert_cooldown = int(policy.get("unknown_alert_cooldown_s", ALERT_COOLDOWN_S))
    patterns = policy.get("probe_profiles", DEFAULT_PROBE_PROFILES)
    budget = probe_budget_s(policy)
    skip_above = probe_skip_above_bytes(policy)
    threshold = int(policy.get("snapshot_threshold_bytes", SNAPSHOT_THRESHOLD_BYTES))
    prev = _read_json(STATE, {}) or {}
    prev_streaks = prev.get("unknown_streak") or {}
    started = time.monotonic()
    dbs = []
    for name, path in find_state_dbs(profile, patterns):
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        # 1. A large store verified ok recently: report that verdict honestly.
        cached = _cached_verdict(name, path, size, prev, policy, now)
        if cached is not None:
            dbs.append(cached)
            continue
        # 2. A store whose walk cannot finish inside what is left of the tick.
        remaining = budget - (time.monotonic() - started)
        est = probe_estimate_s(size, policy)
        if est > remaining:
            dbs.append({"profile": name, "path": str(path), "verdict": "unknown",
                        "via": "budget", "size": size, "estimate_s": round(est, 1),
                        "detail": (f"estimated walk {round(est)}s exceeds remaining "
                                   f"probe budget {round(remaining)}s of {budget}s")})
            continue
        # 3. A store too large to be worth opening at all under this policy
        #    (derived from budget/k, or an explicit operator override).
        if skip_above > 0 and size > skip_above and size >= threshold:
            dbs.append({"profile": name, "path": str(path), "verdict": "unknown",
                        "via": "skipped_large", "size": size,
                        "estimate_s": round(est, 1),
                        "detail": (f"size {size} ({size / 1048576:.0f} MiB) exceeds "
                                   f"probe_skip_above_bytes {skip_above} "
                                   f"({skip_above / 1048576:.0f} MiB); raise "
                                   f"probe_budget_s or prune/VACUUM")})
            continue
        # 4. Real probe, with the timeout derived from this store's size.
        d = _classify_isolated(path, size_bytes=size, policy=policy)
        d.setdefault("size", size)
        d.setdefault("timeout_s", probe_timeout_s(size, policy))
        d["checked_ts"] = now
        d["checked_iso"] = _iso()
        dbs.append(d)
    corrupt = [d["profile"] for d in dbs if d["verdict"] == "corrupted"]
    unknown = [d["profile"] for d in dbs if d["verdict"] == "unknown"]
    # Streaks make 'unknown' a signal instead of a silent constant: a store that
    # cannot be classified N ticks in a row is an incident, not a hiccup.
    streaks: dict[str, int] = {}
    for d in dbs:
        name = d["profile"]
        if d["verdict"] == "unknown":
            streaks[name] = int(prev_streaks.get(name, 0)) + 1
        else:
            streaks[name] = 0
        d["unknown_streak"] = streaks[name]
    unclassifiable = [n for n, s in streaks.items() if s >= streak_limit]
    status = "down" if corrupt else "ok"
    result = {"ts": now, "iso": _iso(), "status": status, "dbs": dbs,
              "corrupt": corrupt, "unknown": unknown,
              "unknown_streak": streaks, "unclassifiable": unclassifiable,
              "probe_policy": {"seconds_per_mb": policy.get("probe_seconds_per_mb",
                                                            PROBE_SECONDS_PER_MB),
                               "budget_s": budget, "skip_above_bytes": skip_above,
                               "min_timeout_s": int(policy.get("probe_min_timeout_s",
                                                               MIN_TIMEOUT_S)),
                               "max_timeout_s": int(policy.get("probe_max_timeout_s",
                                                               SNAPSHOT_TIMEOUT_S)),
                               "large_recheck_s": int(policy.get("large_recheck_s",
                                                                 LARGE_RECHECK_S)),
                               "unknown_alert_streak": UNKNOWN_ALERT_STREAK}}
    if unclassifiable:
        # Loud: a store we cannot classify must page, not sit in JSON.
        detail = "; ".join(
            f"{d['profile']} ({d.get('via')}, {d.get('detail')})"
            for d in dbs if d["profile"] in unclassifiable)
        result["alert"] = alert(
            f"state.db UNCLASSIFIABLE for {streak_limit}+ consecutive "
            f"probes on {os.uname().nodename}: {detail}. Corruption cannot be "
            f"ruled out — a large store needs its probe budget raised "
            f"(probe_seconds_per_mb/probe_budget_s) or the file inspected.",
            alert_topic, alert_cooldown)
        result["alerted"] = True
    try:
        BOT.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(result, indent=2) + "\n")
    except OSError:
        pass
    return result


def probe_state_db() -> dict:
    """Lightweight component probe: read the last result (no quick_check)."""
    st = _read_json(STATE, None)
    if not isinstance(st, dict) or not st.get("ts"):
        return {"status": "ok", "detail": "state.db probe not installed / no result yet"}
    age = time.time() - float(st["ts"])
    corrupt = st.get("corrupt") or []
    if corrupt:
        return {"status": "down", "age_s": round(age, 1), "corrupt": corrupt,
                "detail": f"corrupt state.db: {','.join(corrupt)}"}
    if age > PROBE_MAX_AGE_S:
        # Staleness is a timer-liveness problem (probe_timers alerts on it), not
        # a reason to repair the DB. Stay ok so it never triggers repair.
        return {"status": "ok", "age_s": round(age, 1),
                "detail": f"state.db probe stale ({round(age)}s) — check state-db-guard.timer"}
    unclassifiable = st.get("unclassifiable") or []
    if unclassifiable:
        # Degraded (not down): the store may be perfectly healthy, we just cannot
        # prove it. 'down' would trigger repair-state-db, and repairing on an
        # unproven verdict is how a healthy multi-GB store gets replaced.
        return {"status": "degraded", "age_s": round(age, 1),
                "unknown": st.get("unknown") or [],
                "unclassifiable": unclassifiable,
                "detail": (f"state.db unclassifiable for "
                           f"{UNKNOWN_ALERT_STREAK}+ probes: "
                           f"{','.join(unclassifiable)}")}
    return {"status": "ok", "age_s": round(age, 1), "unknown": st.get("unknown") or [],
            "detail": "state.db quick_check ok"}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Profile state.db integrity probe")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--profile", default=None)
    ap.add_argument("--check-one", default=None, metavar="PATH",
                    help="classify a single DB and print one JSON line (internal)")
    ap.add_argument("--tmp", default=None, metavar="PATH",
                    help="parent-owned snapshot temp path (internal)")
    ap.add_argument("--timeout", type=int, default=None, metavar="S",
                    help="per-DB hang guard in seconds (internal; the parent "
                         "derives it from the store's size)")
    args = ap.parse_args(argv)
    if args.check_one:
        print(json.dumps(classify_db(Path(args.check_one),
                                     tmp_path=Path(args.tmp) if args.tmp else None,
                                     timeout_s=args.timeout),
                         ensure_ascii=False))
        return 0
    result = run(args.profile)
    if args.json:
        print(json.dumps(result, indent=1))
    return 1 if result["status"] == "down" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
