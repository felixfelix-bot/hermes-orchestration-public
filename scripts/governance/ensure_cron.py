#!/usr/bin/env python3
"""ensure_cron.py — idempotent cron convergence (D-132 addendum).

`hermes cron create` appends a new job on every playbook run (the source of the
duplicate gate-tick/completion-watch/etc. jobs). This helper converges the store
to exactly one job per name:

  * 0 matching  -> create one
  * 1 matching  -> leave it
  * >1 matching -> keep the best (schedule match, last run ok) and remove the
                   rest **by ID** (name-based removal raises
                   AmbiguousJobReference)

It mutates only through the `hermes` CLI, and targets the store selected by
``--hermes-home`` (a profile dir is honoured). Exit 0 on success.

Usage:
  ensure_cron.py --name N --script S --schedule "*/30 * * * *" \
      [--deliver local] [--hermes-home PATH] [--hermes-bin PATH]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


def home_dir(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("HERMES_HOME")
    if env:
        return Path(env).expanduser()
    return Path(os.path.expanduser("~/.hermes"))


def load_jobs(home: Path) -> list:
    f = home / "cron" / "jobs.json"
    try:
        d = json.loads(f.read_text())
    except Exception:
        return []
    jobs = d if isinstance(d, list) else d.get("jobs", [])
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return jobs or []


def sched_of(job: dict) -> str:
    s = job.get("schedule") or {}
    return s.get("display") or s.get("expr") or str(s.get("minutes") or "")


def _stable_offset(name: str, modulo: int) -> int:
    if modulo <= 1:
        return 0
    h = hashlib.sha256(name.encode("utf-8")).hexdigest()
    return int(h, 16) % modulo


def jitter_schedule(schedule: str, name: str, window: int = 5) -> str:
    """Deterministically offset a 5-field cron so jobs don't all fire at :00.

    ADR-003/004: dozens of fleet jobs were registered at ``*/N`` and ``:00``,
    producing a thundering-herd at the top of every hour/step. This derives a
    STABLE per-name offset (same name -> same schedule, so the converge stays
    idempotent):

      * ``*/N * * * *`` -> ``M/N * * * *`` with M = hash(name) % N
      * fixed minute M  -> minute shifted by hash(name) % window (mod 60)

    Non-numeric/non-step minutes (ranges, lists) are returned unchanged.
    """
    if int(window) <= 0:
        return schedule
    parts = schedule.split()
    if len(parts) != 5:
        return schedule
    minute = parts[0]
    if minute.startswith("*/"):
        try:
            n = int(minute[2:])
        except ValueError:
            return schedule
        if n > 1:
            parts[0] = f"{_stable_offset(name, n)}/{n}"
        return " ".join(parts)
    if minute.isdigit():
        m = int(minute)
        w = max(1, int(window))
        parts[0] = str((m + _stable_offset(name, w)) % 60)
        return " ".join(parts)
    return schedule


def run(hermes_bin: str, home: Path, *args: str) -> int:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(home)
    proc = subprocess.run([hermes_bin, *args], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc.returncode


def script_resolvable(script: str, home: Path) -> tuple[bool, str]:
    """Can the scheduler actually run ``script`` for jobs in ``home``?

    Mirrors cron/scheduler.py: a relative path resolves under ``home/scripts``
    (``_get_hermes_home()/scripts``), an absolute path must stay inside it
    ("path traversal guard"), and the target must be a file. Card t_a8401ded:
    two roles installed scripts into ``~/.hermes/scripts`` while the jobs ran
    from a profile home, so six ENABLED jobs failed every tick with
    ``Script not found`` and (deliver=local) nothing was alerted. Converging a
    job is the last moment this is cheap to catch, so it is reported here too.

    Returns (ok, reason-when-not).
    """
    scripts_dir = home / "scripts"
    raw = Path(script).expanduser()
    path = raw if raw.is_absolute() else scripts_dir / raw
    if raw.is_absolute():
        try:
            path.resolve().relative_to(scripts_dir.resolve())
        except ValueError:
            return False, f"resolves outside {scripts_dir} (scheduler blocks it)"
    if not path.exists():
        return False, f"not found: {path}"
    if not path.is_file():
        return False, f"not a file: {path}"
    return True, ""


def main(argv) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--script", required=True)
    ap.add_argument("--schedule", required=True)
    ap.add_argument("--deliver", default="local")
    ap.add_argument("--repeat", type=int, default=None,
                    help="one-shot limit passed to cron create (e.g. 1); "
                         "omit for a recurring job")
    ap.add_argument("--workdir", default=None,
                    help="absolute workdir for the job (passed to cron create)")
    ap.add_argument("--create-if-missing", action="store_true",
                    help="create the job when none exists (default: dedupe only)")
    ap.add_argument("--hermes-home", default=None)
    ap.add_argument("--hermes-bin", default="hermes")
    ap.add_argument("--jitter", type=int, default=0,
                    help="spread jobs off :00/:step; window in minutes for a "
                         "fixed-minute schedule (0 = off, default). Stable per "
                         "--name so the converge stays idempotent.")
    args = ap.parse_args(argv)

    schedule = (jitter_schedule(args.schedule, args.name, args.jitter)
                if args.jitter > 0 else args.schedule)
    home = home_dir(args.hermes_home)
    jobs = load_jobs(home)
    matches = [j for j in jobs if (j.get("name") or "") == args.name]

    def score(j):
        # Order of precedence: (1) the schedule the role intends, (2) an ENABLED
        # job over a disabled one, (3) a healthy last run. (2) is essential:
        # 2026-10-09 measured 17 duplicate live crons, and a copy paused by the
        # cron-failure-breaker ties on (1) and (3) — without (2) file order could
        # make a converge DELETE the live monitor and KEEP the paused copy,
        # silently switching the monitor off. See card t_75227fa9.
        return (0 if sched_of(j) == schedule else 1,
                0 if j.get("enabled", True) else 1,
                0 if j.get("last_status") == "ok" else 1)

    actions = []
    ok = True
    if len(matches) > 1:
        keeper = sorted(matches, key=score)[0]
        for j in matches:
            if j.get("id") != keeper.get("id"):
                rc = run(args.hermes_bin, home, "cron", "remove", j["id"])
                actions.append(f"removed:{j['id']}" if rc == 0 else f"remove-failed:{j['id']}")
                ok = ok and rc == 0
        matches = [keeper]

    if not matches:
        if not args.create_if_missing:
            actions.append("absent")
        else:
            create_args = ["cron", "create", "--no-agent",
                           "--script", args.script, "--name", args.name,
                           "--deliver", args.deliver]
            if args.repeat is not None:
                create_args += ["--repeat", str(args.repeat)]
            if args.workdir:
                create_args += ["--workdir", args.workdir]
            create_args.append(schedule)
            rc = run(args.hermes_bin, home, *create_args)
            actions.append("created" if rc == 0 else f"create-failed:{rc}")
            ok = ok and rc == 0
    else:
        # Exactly one job by name: converge its schedule/script/no_agent in place.
        # Previously this branch left ANY existing single job untouched, so a role
        # that changed a job's script or schedule could never take effect
        # (measured 2026-10-09: switching fleet-handshake-release from a daily
        # report to a */30 apply wrapper needed a manual remove+recreate on every
        # node). `hermes cron edit <id>` mutates the job in place, preserving its
        # id/history. `deliver` is not compared (its stored shape is CLI-specific).
        job = sorted(matches, key=score)[0]
        diffs = []
        if sched_of(job) != schedule:
            diffs.append("schedule")
        if (job.get("script") or "") != (args.script or ""):
            diffs.append("script")
        if not bool(job.get("no_agent", False)):
            diffs.append("no_agent")
        if diffs:
            edit_args = ["cron", "edit", str(job.get("id")), "--schedule", schedule,
                         "--script", args.script, "--no-agent"]
            if args.workdir:
                edit_args += ["--workdir", args.workdir]
            rc = run(args.hermes_bin, home, *edit_args)
            actions.append(("updated:" + ",".join(diffs)) if rc == 0
                           else "edit-failed:%d" % rc)
            ok = ok and rc == 0
        else:
            actions.append("present")

    # Deploy-time parity check (card t_a8401ded): say it HERE, not at 3am.
    ok_script, why = script_resolvable(args.script, home)
    if not ok_script:
        print(f"{args.name}: WARN script {args.script!r} is not resolvable by the "
              f"scheduler ({why}) — the job fails on every tick; install it into "
              f"{home}/scripts/", file=sys.stderr)
        actions.append(f"WARN-script-unresolvable({why})")

    print(f"{args.name}: {', '.join(actions)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
