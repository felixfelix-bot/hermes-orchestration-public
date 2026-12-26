#!/usr/bin/env python3
"""Regression guard: the background cron load must not silently creep back.

Context (2026-10-11, ``~/worktrees/load-audit/REPORT.md``): the manager cron
store carried 240 jobs / 174 enabled, of which ~50% of the CPU cost came from a
handful of jobs polling far faster than their input can change, plus a set of
pure-waste entries (a duplicate monitor, four empty-output jobs, a duplicated
``aux-model-audit`` crontab line and three no-op "comment-only" cron lines).

The cuts are expressed as IaC (``config/desired/cron/jobs.desired.json`` +
``state/crontab.txt``).  This suite is the ratchet: it fails if the waste returns
or if a "stretched" schedule is quietly tightened back to its old cadence.

Deliberately narrow -- it pins the *specific* decisions, not a global policy:

* no two ENABLED desired jobs may share a script, except explicitly allow-listed
  pairs that do distinct work at distinct times (``peak_alert.sh``);
* the four stretched jobs must keep at least their new interval;
* the five deleted jobs must stay out of the desired state;
* the parked jobs must stay declared-but-disabled;
* the desired user crontab must carry no duplicated command line and no
  "comment-only" cron line (a schedule whose command is just a ``#comment``).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DESIRED = REPO / "config" / "desired" / "cron" / "jobs.desired.json"
CRONTAB = REPO / "state" / "crontab.txt"

# Scripts legitimately shared by >1 enabled job, keyed to the reason.
SHARED_SCRIPT_ALLOWLIST = {
    # peak-start (30 11 * * *) and peak-end (30 15 * * *) call the same alert
    # helper at two different fixed times -- two jobs, two distinct purposes.
    "peak_alert.sh",
}

# job name -> minimum interval in minutes it must keep (the TUNE decisions).
STRETCHED_MIN_INTERVAL_MIN = {
    "review-loop-detect": 60,   # */15 -> 0 * * * *   (largest single CPU cost)
    "kanban-html-viewer": 60,   # */15 -> 0 * * * *
    "tg-session-watcher": 10,   # */2  -> */10
    "provider-probe": 10,       # 0/2  -> */10
}

# job names removed as pure waste (duplicate monitor / empty output).
DELETED_JOBS = {
    "buzz-relay-poll",            # duplicate of buzz-relay-watch (same script)
    "meshcore-pr-2739-monitor",   # 11 consecutive empty outputs
    "fips-exit-daily-health",     # empty output every day
    "ctx-stale-reminder",         # empty output on 7 of last runs
    "ctx-archive-sweep",          # empty output
}

# jobs triaged as "real monitor, no trivial fix" -> parked (disabled).
PARKED_JOBS = {
    "reviewer-family-check",
    "truth-price-audit",
    "lane-capacity-staleness",
}


@pytest.fixture(scope="module")
def desired() -> dict:
    assert DESIRED.is_file(), f"missing {DESIRED}"
    return json.loads(DESIRED.read_text())["jobs"]


def interval_minutes(schedule) -> int | None:
    """Interval in minutes for the schedule shapes this repo uses.

    Handles the interval-schedule dict (``{"kind": "interval", "minutes": N}``)
    and the cron shapes ``*/N * * * *`` / ``0/N * * * *`` / ``0 * * * *`` /
    ``M 0/N * * * *``.  Returns None when the shape is not understood (the
    caller then skips the bound rather than guessing).
    """
    if not isinstance(schedule, dict):
        return None
    if schedule.get("kind") == "interval":
        minutes = schedule.get("minutes")
        return int(minutes) if minutes else None
    expr = schedule.get("expr") or schedule.get("display")
    if not isinstance(expr, str):
        return None
    parts = expr.split()
    if len(parts) != 5:
        return None
    minute, hour = parts[0], parts[1]
    # */N or 0/N in the minute field -> every N minutes
    for field in (minute,):
        if field.startswith("*/") or field.startswith("0/"):
            try:
                return int(field.split("/", 1)[1])
            except ValueError:
                return None
    if minute == "0":
        # hourly: "0 * * * *"
        if hour in ("*", "0/1", "*/1"):
            return 60
        if hour.startswith("*/") or hour.startswith("0/"):
            try:
                return int(hour.split("/", 1)[1]) * 60
            except ValueError:
                return None
    return None


def test_no_duplicate_script_targets(desired):
    """Two enabled jobs sharing one script is (almost always) a duplicate monitor.

    ``buzz-relay-poll`` and ``buzz-relay-watch`` both ran ``buzz-relay-watch.py``
    on overlapping cadences; the slow copy was pure waste.
    """
    seen: dict[str, list[str]] = {}
    for job in desired.values():
        if job.get("enabled", True) is False:
            continue
        script = job.get("script")
        if not script:
            continue
        seen.setdefault(script, []).append(job.get("name"))
    dupes = {
        s: names for s, names in seen.items()
        if len(names) > 1 and s not in SHARED_SCRIPT_ALLOWLIST
    }
    assert not dupes, (
        "enabled desired-state jobs share a script target (duplicate monitor?): "
        f"{dupes}"
    )


@pytest.mark.parametrize("job_name,min_minutes", sorted(STRETCHED_MIN_INTERVAL_MIN.items()))
def test_stretched_jobs_keep_their_interval(desired, job_name, min_minutes):
    """The stretched schedules must not be quietly tightened back.

    A job that is at least as slow as its new interval passes; the old cadences
    (15m / 2m / 2m) fail.
    """
    matches = [j for j in desired.values() if j.get("name") == job_name]
    assert matches, f"{job_name} is not declared in the desired cron state"
    intervals = [interval_minutes(j.get("schedule")) for j in matches]
    assert all(i is not None for i in intervals), (
        f"{job_name}: unparseable schedule(s) {[j.get('schedule') for j in matches]}"
    )
    bad = [i for i in intervals if i < min_minutes]
    assert not bad, (
        f"{job_name} runs every {bad} min but must stay >= {min_minutes} min"
    )


@pytest.mark.parametrize("job_name", sorted(DELETED_JOBS))
def test_waste_jobs_stay_deleted(desired, job_name):
    """Pure-waste jobs must not be re-declared into the desired state."""
    assert not [j for j in desired.values() if j.get("name") == job_name], (
        f"{job_name} was retired as pure waste and must not return to the "
        "desired cron state"
    )


@pytest.mark.parametrize("job_name", sorted(PARKED_JOBS))
def test_parked_jobs_are_declared_but_disabled(desired, job_name):
    """Jobs parked after triage stay declared (reversible) but off."""
    matches = [j for j in desired.values() if j.get("name") == job_name]
    assert matches, f"{job_name} must stay declared in the desired cron state"
    assert all(j.get("enabled") is False for j in matches), (
        f"{job_name} was parked (disabled) after triage; enabled={[j.get('enabled') for j in matches]}"
    )


def _crontab_path() -> Path | None:
    """Locate the desired user crontab.

    ``state/crontab.txt`` is a live-file desired state (gitignored, restored to
    the live crontab by ``scripts/sync/state_sync.py`` / role 23-state-sync), so
    it is normally materialised only in the canonical checkout — not in a
    git worktree or a fresh CI clone.  Prefer this checkout, then the canonical
    repo dir; ``None`` means the test skips rather than guessing.
    """
    for cand in (CRONTAB, Path.home() / "hermes-orchestration" / "state" / "crontab.txt"):
        if cand.is_file():
            return cand
    return None


def _crontab_lines() -> list[str]:
    path = _crontab_path()
    if path is None:
        pytest.skip("desired crontab (state/crontab.txt) not materialised in this checkout")
    return path.read_text().splitlines()


def _normalized_command(command: str) -> str:
    """Comparable form of a cron command.

    Two lines that RUN the same thing must compare equal even when they differ
    only by quoting or a trailing ``#comment`` (the duplicated aux-model-audit
    line differed by exactly an inline description inside its shell ``-c``
    payload).  Quotes are dropped, whitespace collapsed, and any comment tail
    removed.
    """
    text = command.replace("'", "").replace('"', "")
    text = " ".join(text.split())
    cut = text.find(" #")
    if cut != -1:
        text = text[:cut].rstrip()
    return text


def test_crontab_has_no_duplicate_commands():
    """The duplicated ``aux-model-audit`` line must not come back."""
    commands: dict[tuple, int] = {}
    for line in _crontab_lines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # A cron line: 5 schedule fields then the command.
        fields = stripped.split(None, 5)
        if len(fields) < 6:
            continue
        key = (tuple(fields[:5]), _normalized_command(fields[5]))
        commands[key] = commands.get(key, 0) + 1
    dupes = [k for k, n in commands.items() if n > 1]
    assert not dupes, f"duplicated crontab command line(s): {dupes}"


def test_crontab_has_no_comment_only_cron_lines():
    """A line whose schedule is followed only by a ``#comment`` runs nothing.

    ``0 */6 * * * # Plebeian Market State Backup`` and its two siblings spawned
    an empty shell 4+24+1 times/day for no work.
    """
    offenders = []
    for line in _crontab_lines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        fields = stripped.split(None, 5)
        if len(fields) < 6:
            continue
        if fields[5].lstrip().startswith("#"):
            offenders.append(stripped)
    assert not offenders, f"comment-only cron line(s) in the desired crontab: {offenders}"
