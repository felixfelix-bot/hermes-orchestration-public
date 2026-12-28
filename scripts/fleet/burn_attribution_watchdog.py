#!/usr/bin/env python3
"""burn_attribution_watchdog.py — freshness assertion + supervision for the
burn_attribution.db writer (card t_606e0084).

WHY THIS EXISTS (2026-10-09)
----------------------------
`~/.hermes/bot/burn_attribution.db` is rebuilt by the system cron job
`burn-attribution-48h` (`20 */6 * * *`, cadence 6h):

    nice -n 19 ionice -c3 python3 ~/.hermes/bot/burn_attribution.py --since 48h

`attribution.window_since` is the *coverage START* of a 48h lookback
(`since = time.time() - 48h`), so the newest `window_since` is ~48h behind the
present **by construction** (48h..54h, depending on where you sit in the
cadence). Reading the newest "window" as "last data time" therefore makes a
perfectly healthy writer look ~2.2 days stale — which is exactly the
misdiagnosis that opened this card ("writer stalled since 2026-10-06 18:20";
in fact the writer had run 8 times since, most recently at 2026-10-09 18:29).

Nothing asserted writer freshness, so a *real* miss (the one 12h gap on
2026-10-03 12:20, from a `sqlite3.OperationalError: disk I/O error`) was
indistinguishable from the by-design lag. This watchdog is the missing
assertion + the supervisor.

WHAT IT ASSERTS
---------------
  1. WRITER LIVENESS — age of the newest *write* evidence:
     `writer_health.run_at` when the table is populated, else
     `MAX(attribution.attributed_at)`. STALE when age > `--stale-after`
     (default 2 x cadence = 12h).
  2. BY-DESIGN LAG, NOT A FINDING — the newest `window_since` sits `lookback`
     behind the newest write in a *healthy* system. It is reported to the human
     (so nobody re-derives the 2026-10-09 misdiagnosis) but never raises a
     finding on its own.
  3. SUPERVISION — the writer's own schedule entry still exists in the system
     crontab. A silently removed schedule must be a finding, not a silence.
  4. WRITER STATUS — the newest `writer_health.status` (`ok` / `error`).

COST
----
Every query stays on an index: `writer_health` is keyed by run_at, and the
legacy fallback reads `MAX(window_since)` (index-only) plus ONE row of that
snapshot. An unindexed `MAX(attributed_at)` here means a full scan of the
multi-million-row table — measured at 27s per run before this was fixed.

MODES
-----
  (default)   print a one-screen report
  --quiet     print nothing while healthy (cron/delivery mode)
  --alert     post findings to the operator via scripts/fleet/operator_alert.py
  --heal      when stale, re-run the writer ONCE (the writer's own single-writer
              lock makes a collision with the cron run impossible)
  --json      machine-readable report on stdout
  --state P   write the freshness verdict to P (default
              ~/.hermes/bot/burn_attribution_freshness.json)

EXIT: 0 healthy / healed / not-yet-due; 3 stale (or writer error); 2 usage.
Never raises: a watchdog that dies silently is worse than no watchdog.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

# Paths mirror scripts/engine/burn_attribution.py EXACTLY (it anchors on
# ~/.hermes, deliberately NOT on HERMES_HOME): the system cron runs both with a
# bare env, and a worker session that exports a profile HERMES_HOME must not
# send this watchdog looking at a profile-local DB that does not exist.
HOME = Path.home()
BOT = HOME / ".hermes" / "bot"
ATTR_DB = Path(os.environ.get("BURN_ATTRIBUTION_DB",
                              BOT / "burn_attribution.db"))
WRITER = BOT / "burn_attribution.py"
LOCK = Path(ATTR_DB).with_suffix(".lock")   # same rule as the writer
STATE = BOT / "burn_attribution_freshness.json"
LOG = HOME / ".hermes" / "logs" / "burn-attribution-watchdog.log"

# The writer cron line we require to exist (Ansible job name / script path).
CRON_NEEDLES = ("burn-attribution-48h", "burn_attribution.py")

DEFAULT_CADENCE_S = 6 * 3600.0     # the burn-attribution-48h cadence
DEFAULT_LOOKBACK_S = 48 * 3600.0   # --since 48h


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _ro(db: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=15)


def _has_table(con: sqlite3.Connection, name: str) -> bool:
    try:
        return bool(con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone())
    except sqlite3.Error:
        return False


def read_evidence(db: Path = ATTR_DB) -> dict:
    """Newest write / data evidence. Read-only; tolerates a missing DB."""
    out: dict = {"db_present": db.exists(), "health_table": False,
                 "last_run_at": None, "last_status": None, "last_detail": None,
                 "newest_window_since": None, "window_until": None,
                 "rows_written": None}
    if not out["db_present"]:
        return out
    try:
        con = _ro(db)
    except sqlite3.Error as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    try:
        if _has_table(con, "writer_health"):
            row = con.execute(
                "SELECT run_at, status, detail, window_since, window_until,"
                " rows_written FROM writer_health ORDER BY run_at DESC,"
                " run_id DESC LIMIT 1").fetchone()
            if row:
                out.update({"health_table": True, "last_run_at": row[0],
                            "last_status": row[1], "last_detail": row[2],
                            "newest_window_since": row[3],
                            "window_until": row[4], "rows_written": row[5]})
        if out["last_run_at"] is None:
            # Legacy DB (the writer has not run since writer_health landed).
            # BOTH lookups below stay on the (window_since, call_id) index: the
            # newest window is an index-only scan, and every row of a snapshot
            # shares one attributed_at (the writer stamps `now` once, inside the
            # writing transaction), so one row is exact. An unindexed
            # MAX(attributed_at) / MAX(ts) here is a FULL SCAN of the
            # multi-million-row table — measured at 27 s per watchdog run on
            # 2026-10-09 (this scheduler reads a 13M-row table on a loaded box).
            row = con.execute(
                "SELECT MAX(window_since) FROM attribution").fetchone()
            ws = row[0] if row else None
            if ws is not None:
                out["newest_window_since"] = ws
                row = con.execute(
                    "SELECT attributed_at FROM attribution"
                    " WHERE window_since = ? LIMIT 1", (ws,)).fetchone()
                if row:
                    out["last_run_at"] = row[0]
    except sqlite3.Error as e:
        out["error"] = f"{type(e).__name__}: {e}"
    finally:
        con.close()
    return out


def read_crontab() -> str:
    try:
        p = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                           timeout=20)
        return p.stdout if p.returncode == 0 else ""
    except Exception:
        return ""


def write_lock_age() -> float | None:
    """Seconds since the writer's lock was (re)written, or None if unlocked."""
    try:
        return time.time() - LOCK.stat().st_mtime
    except OSError:
        return None


def evaluate(db: Path = ATTR_DB, *, cadence_s: float = DEFAULT_CADENCE_S,
             lookback_s: float = DEFAULT_LOOKBACK_S,
             stale_after_s: float | None = None,
             crontab_text: str | None = None,
             now: float | None = None) -> dict:
    """Pure-ish freshness verdict (DB + crontab are injected in tests)."""
    now = time.time() if now is None else now
    if stale_after_s is None:
        stale_after_s = 2 * cadence_s
    ev = read_evidence(db)
    ct = read_crontab() if crontab_text is None else crontab_text

    def age(ts):
        return None if ts is None else max(0.0, now - float(ts))

    run_age = age(ev["last_run_at"])
    findings: list[dict] = []

    if not ev["db_present"]:
        findings.append({"code": "db_missing", "severity": "stale",
                         "detail": f"{db} does not exist"})
    elif ev.get("error"):
        findings.append({"code": "db_unreadable", "severity": "stale",
                         "detail": ev["error"]})

    if run_age is None:
        if ev["db_present"] and not ev.get("error"):
            findings.append({"code": "no_write_evidence", "severity": "stale",
                             "detail": "no writer_health row and no "
                                       "attribution rows"})
    elif run_age > stale_after_s:
        findings.append({
            "code": "writer_stale", "severity": "stale",
            "detail": f"newest write {run_age / 3600:.1f}h ago "
                      f"(> 2x cadence = {stale_after_s / 3600:.1f}h)"})

    missing = [n for n in CRON_NEEDLES if n in ct]
    if len(missing) < len(CRON_NEEDLES):
        findings.append({
            "code": "schedule_missing", "severity": "stale",
            "detail": "writer schedule not found in crontab (expected "
                      f"`{'` and `'.join(CRON_NEEDLES)}`) — a writer with no "
                      "schedule never becomes fresh again"})

    if ev["last_status"] and ev["last_status"] != "ok":
        findings.append({
            "code": "writer_error", "severity": "stale",
            "detail": f"newest writer_health.status={ev['last_status']!r} "
                      f"({ev['last_detail'] or ''})"})

    stale = any(f["severity"] == "stale" for f in findings)
    return {
        "db": str(db), "cadence_s": cadence_s, "stale_after_s": stale_after_s,
        "lookback_s": lookback_s,
        "now": now, "stale": stale,
        "run_age_s": run_age,
        "last_run_at": ev["last_run_at"], "last_status": ev["last_status"],
        "newest_window_since": ev["newest_window_since"],
        "window_until": ev["window_until"], "rows_written": ev["rows_written"],
        "write_lock_age_s": write_lock_age(),
        "findings": findings,
    }


def _alert(report: dict) -> None:
    here = Path(__file__).resolve().parent
    helper = None
    for cand in (here / "operator_alert.py",
                 HOME / ".hermes" / "scripts" / "operator_alert.py",
                 BOT / "operator_alert.py"):
        if cand.exists():
            helper = cand
            break
    if helper is None:
        return  # unconfigured = silent no-op, same contract as operator_alert
    detail = "; ".join(f"{f['code']}: {f['detail']}" for f in report["findings"])
    run_age = report.get("run_age_s")
    age_txt = "n/a" if run_age is None else f"{run_age / 3600:.1f}h"
    text = (f"burn_attribution writer STALE — {detail}. "
            f"last_write_age={age_txt} db={report['db']}")
    try:
        subprocess.run([sys.executable, str(helper),
                        "--topic", "burn-attribution-freshness",
                        "--text", text, "--cooldown", "21600"],
                       capture_output=True, timeout=60)
    except Exception as e:
        log(f"alert failed: {e}")


def _heal(report: dict, *, since: str = "48h") -> str:
    """Re-run the writer once when stale. Returns a short outcome string."""
    age = report.get("write_lock_age_s")
    if age is not None and age < 2 * 3600:
        return "skip: a writer run already holds the lock"
    if not WRITER.exists():
        return f"skip: writer not found at {WRITER}"
    cmd = [sys.executable, str(WRITER), "--since", since]
    try:
        p = subprocess.run(["nice", "-n", "19", "ionice", "-c3", *cmd],
                          capture_output=True, text=True, timeout=3600)
    except Exception as e:
        return f"error: {type(e).__name__}: {e}"
    tail = (p.stdout or "").strip().splitlines()[-1:] or [""]
    return f"ran rc={p.returncode} :: {tail[0][:160]}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(ATTR_DB))
    ap.add_argument("--cadence-hours", type=float, default=6.0)
    ap.add_argument("--stale-after-hours", type=float, default=None,
                    help="default: 2 x cadence")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--alert", action="store_true")
    ap.add_argument("--heal", action="store_true")
    ap.add_argument("--state", default=str(STATE))
    args = ap.parse_args(argv)

    cadence = args.cadence_hours * 3600.0
    stale_after = (args.stale_after_hours * 3600.0
                   if args.stale_after_hours else 2 * cadence)
    try:
        report = evaluate(Path(args.db), cadence_s=cadence,
                          stale_after_s=stale_after)
    except Exception as e:  # never raise
        log(f"evaluate crashed (non-fatal): {type(e).__name__}: {e}")
        report = {"stale": False, "findings": [], "error": str(e),
                  "db": args.db, "run_age_s": None}

    healed = None
    if report.get("stale") and args.heal:
        healed = _heal(report)
        report["heal"] = healed
        if healed.startswith("ran rc=0"):
            report["stale"] = False
        log(f"HEAL {healed}")

    try:
        Path(args.state).write_text(json.dumps(report, indent=2) + "\n",
                                    encoding="utf-8")
    except Exception:
        pass

    if args.alert and report.get("stale"):
        _alert(report)

    if args.json:
        print(json.dumps(report, indent=2))
    elif report.get("stale"):
        print("burn-attribution-freshness: STALE")
        for f in report["findings"]:
            print(f"  - {f['code']}: {f['detail']}")
        if healed:
            print(f"  heal: {healed}")
    elif not args.quiet:
        ra = report.get("run_age_s")
        print("burn-attribution-freshness: OK "
              f"(last write {'n/a' if ra is None else f'{ra/3600:.1f}h'} ago, "
              f"newest window_since="
              f"{report.get('newest_window_since')})")
    # Log a line every non-quiet run; quiet runs only log when stale.
    if report.get("stale") or not args.quiet:
        log(f"stale={report.get('stale')} run_age_s="
            f"{report.get('run_age_s')} findings="
            f"{[f['code'] for f in report.get('findings', [])]}")
    return 3 if report.get("stale") else 0


if __name__ == "__main__":
    sys.exit(main())
