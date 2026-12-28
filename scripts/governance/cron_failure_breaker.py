#!/usr/bin/env python3
"""cron_failure_breaker.py — two tries, then stop paging and investigate.

CONTRACT (no_agent cron): prints NOTHING, exits 0 when every job is healthy.
Any stdout from this job is delivered to the operator verbatim, so the healthy
path is pure silence.

WHY (2026-10-09). A monitor that is already broken keeps paging. Four enabled
no_agent jobs were found paging the operator on a loop after their scripts broke:
`fleet-visibility` had failed 5/5 scheduled runs, `kalman-dashboard-refresh` 12,
`session-health` 8, `blossom-wot-cleanup` 5. Each failure is delivered as its own
alert, so a broken job produces an alert every 10–15 minutes forever. The
operator's rule: **two tries is enough; after that we investigate why the job
failed and find a workaround** — never a third identical page.

BEHAVIOUR. For each ENABLED cron job, read its most recent finished executions
from the scheduler's `executions.db` (in-flight `claimed`/`running` rows are
ignored — they are not evidence). When the last N (default 2,
``--max-fails``/``CRON_BREAKER_MAX_FAILS``) finished rows are ALL ``failed``:

  * pause the job (``hermes cron pause <job_id>``) so it stops paging,
  * remember it in the state file so it is announced exactly once,
  * print ONE line: what failed, how many times, the last error, and the exact
    resume command to run once the cause is fixed.

A job whose failures stop is forgotten (state entry dropped), so a later
regression is announced again. Jobs already disabled are left alone.

Deliberately NOT doing: auto-resuming or auto-retrying. The whole point is that
a repeated failure needs a human/agent to look at the *cause*; blind retry is
what produced the noise.

State file lives in the fleet bot dir (~/.hermes/bot), NOT under HERMES_HOME and
NOT under a per-day directory — the cron scheduler sets HERMES_HOME to the
profile dir, and a per-day path can never be read back (both mistakes have
bitten us; see fleet_visibility_check.py, 2026-10-09).
"""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

FAILED = "failed"
FINISHED = ("completed", "failed")

DEFAULT_BOT = Path(os.environ.get("FLEET_BOT_DIR") or (Path.home() / ".hermes" / "bot"))


class Quarantine(object):
    """A job that hit the failure limit and must stop paging."""

    def __init__(self, job_id, name, fails, error):
        self.job_id = job_id
        self.name = name
        self.fails = fails
        self.error = error

    def __repr__(self):
        return "Quarantine(%s, %s)" % (self.job_id, self.name)


def _one_line(text, limit=300):
    """Collapse a multi-line error into a single deliverable line."""
    flat = " ".join((text or "").split())
    return flat[:limit]


def decide(jobs, executions, max_fails, state):
    """PURE: which enabled jobs have failed max_fails times in a row?

    jobs:        {job_id: {"name": str, "enabled": bool}}
    executions:  {job_id: [(status, claimed_at, error), ...]} newest first
    max_fails:   consecutive finished failures that trip the breaker
    state:       {job_id: {...}} already-announced jobs
    Returns list[Quarantine] for newly tripped jobs only.
    """
    out = []
    for job_id, meta in sorted(jobs.items()):
        if not meta.get("enabled", True):
            continue
        if job_id in state:
            continue  # already announced; we do not nag
        rows = [r for r in executions.get(job_id, []) if r[0] in FINISHED]
        if len(rows) < max_fails:
            continue
        window = rows[:max_fails]
        if not all(r[0] == FAILED for r in window):
            continue
        out.append(Quarantine(job_id, meta.get("name") or job_id, max_fails,
                              _one_line(window[0][2])))
    return out


def forget_recovered(state, jobs, executions):
    """PURE: drop state entries for jobs that are no longer failing."""
    kept = {}
    for job_id, meta in state.items():
        rows = [r for r in executions.get(job_id, []) if r[0] in FINISHED]
        if rows and rows[0][0] != FAILED:
            continue  # recovered — forget it so a regression pages again
        kept[job_id] = meta
    return kept


def load_executions(db_paths, limit=20):
    """Read the newest `limit` rows per job from each existing executions.db.

    A missing/unreadable DB is skipped — the breaker must never be the reason a
    cron run fails.
    """
    out = {}
    for db in db_paths:
        if not db or not os.path.exists(db):
            continue
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            try:
                cur = con.execute(
                    "SELECT job_id, status, claimed_at, COALESCE(error,'') "
                    "FROM executions ORDER BY claimed_at DESC")
                for job_id, status, claimed_at, error in cur.fetchall():
                    bucket = out.setdefault(job_id, [])
                    if len(bucket) < limit:
                        bucket.append((status, claimed_at, error))
            finally:
                con.close()
        except sqlite3.Error:
            continue
    return out


def load_jobs(paths):
    """Enabled jobs from jobs.json (list or {"jobs": [...]})."""
    jobs = {}
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        try:
            data = json.loads(Path(p).read_text())
        except (OSError, ValueError):
            continue
        entries = data.get("jobs", data) if isinstance(data, dict) else data
        if isinstance(entries, dict):
            entries = [dict(v, id=v.get("id") or k) for k, v in entries.items()]
        for jb in entries or []:
            jid = jb.get("id") or jb.get("job_id")
            if jid:
                jobs.setdefault(jid, {"name": jb.get("name") or jid,
                                      "enabled": jb.get("enabled", True),
                                      "hermes_home": _home_for_jobs_file(p)})
    return jobs


def default_db_paths():
    """Every executions.db the scheduler may own, newest-first by existence."""
    env = os.environ.get("CRON_BREAKER_DB")
    if env:
        return [p for p in env.split(os.pathsep) if p]
    home = Path.home() / ".hermes"
    paths = [home / "cron" / "executions.db"]
    paths += sorted(home.glob("profiles/*/cron/executions.db"))
    return [str(p) for p in paths]


def _home_for_jobs_file(path):
    """HERMES_HOME that owns `path` (`<home>/cron/jobs.json` -> `<home>`).

    Needed because the breaker inspects several stores but the CLI acts on one, so a
    pause must be issued with the store's own HERMES_HOME or it returns "not found".
    """
    try:
        return str(Path(path).resolve().parent.parent)
    except Exception:  # noqa: BLE001
        return None


def default_jobs_paths():
    env = os.environ.get("CRON_BREAKER_JOBS")
    if env:
        return [p for p in env.split(os.pathsep) if p]
    home = Path.home() / ".hermes"
    return [str(home / "cron" / "jobs.json")] + \
           [str(p) for p in sorted(home.glob("profiles/*/cron/jobs.json"))]


def _hermes_candidates(hermes_bin):
    """Interpreters to try, best first.

    2026-10-19: the bare `hermes` launcher execs a pinned tool-python that does NOT have
    PyYAML installed, so `hermes cron pause` died with
    `ModuleNotFoundError: No module named 'yaml'` — the breaker could therefore NEVER
    pause anything on this host and re-paged the same job every 15 minutes forever
    ("PAUSE FAILED ... | pause failed: Traceback ... import yaml"). The venv interpreter
    has every dependency, so prefer it and keep the configured binary as a fallback.
    """
    out = []
    venv = Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "hermes"
    if venv.exists():
        out.append(str(venv))
    if hermes_bin and hermes_bin not in out:
        out.append(hermes_bin)
    return out


def pause_job(hermes_bin, job_id, hermes_home=None):
    """Pause via the sanctioned CLI. Returns (ok, detail).

    `hermes_home` selects WHICH cron store to act on: the breaker discovers jobs from both
    ~/.hermes/cron/jobs.json and profiles/*/cron/jobs.json, and a bare CLI call resolves
    only the ambient home, so a job found in another store reported "not found".
    """
    env = dict(os.environ)
    if hermes_home:
        env["HERMES_HOME"] = str(hermes_home)
    last = ""
    for binpath in _hermes_candidates(hermes_bin):
        try:
            proc = subprocess.run([binpath, "cron", "pause", job_id],
                                  capture_output=True, text=True, timeout=60, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            last = str(exc)
            continue
        if proc.returncode == 0 and "not found" not in ((proc.stdout or "") + (proc.stderr or "")).lower():
            return True, ""
        last = _one_line(proc.stderr or proc.stdout)
    return False, last


def main(argv=None):
    ap = argparse.ArgumentParser(description="pause cron jobs stuck in a failure loop")
    ap.add_argument("--db", action="append", default=[], help="executions.db (repeatable)")
    ap.add_argument("--jobs", action="append", default=[], help="jobs.json (repeatable)")
    ap.add_argument("--state", default=str(DEFAULT_BOT / "cron_failure_breaker.json"))
    ap.add_argument("--max-fails", type=int,
                    default=int(os.environ.get("CRON_BREAKER_MAX_FAILS", "2")),
                    help="consecutive failures before pausing (default 2)")
    ap.add_argument("--hermes-bin", default=os.environ.get("HERMES_BIN", "hermes"))
    ap.add_argument("--dry-run", action="store_true", help="report without pausing")
    ap.add_argument("--json", action="store_true", help="always print a JSON report")
    args = ap.parse_args(argv)

    db_paths = args.db or default_db_paths()
    jobs_paths = args.jobs or default_jobs_paths()
    state_path = Path(args.state)

    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text()) or {}
        except (OSError, ValueError):
            state = {}

    jobs = load_jobs(jobs_paths)
    executions = load_executions(db_paths)
    state = forget_recovered(state, jobs, executions)
    tripped = decide(jobs, executions, args.max_fails, state)

    actions = []
    for q in tripped:
        if args.dry_run:
            detail = "would pause"
            ok = True
        else:
            ok, detail = pause_job(args.hermes_bin, q.job_id,
                                   hermes_home=(jobs.get(q.job_id) or {}).get("hermes_home"))
        actions.append({"job_id": q.job_id, "name": q.name, "fails": q.fails,
                        "error": q.error, "paused": bool(ok), "detail": detail,
                        "dry_run": bool(args.dry_run)})
        if ok and not args.dry_run:
            state[q.job_id] = {"announced_at": int(time.time()), "fails": q.fails,
                               "name": q.name, "error": q.error}

    if not args.dry_run:
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, indent=2) + "\n")
        except OSError:
            pass

    if args.json:
        print(json.dumps({"checked_jobs": len(jobs), "tripped": actions,
                          "max_fails": args.max_fails}, indent=2))
        return 0

    for a in actions:
        if a["dry_run"]:
            line = ("CRON-BREAKER: would pause %s (%s) after %d consecutive failures "
                    "— last error: %s"
                    % (a["name"], a["job_id"], a["fails"], a["error"] or "(none)"))
        else:
            verb = "paused" if a["paused"] else "PAUSE FAILED"
            line = ("CRON-BREAKER: %s %s (%s) after %d consecutive failures — last error: %s"
                    % (verb, a["name"], a["job_id"], a["fails"], a["error"] or "(none)"))
            if not a["paused"]:
                line += " | pause failed: %s" % a["detail"]
            line += " | after fixing the cause: hermes cron resume %s" % a["job_id"]
        print(line)

    return 0


if __name__ == "__main__":
    sys.exit(main())
