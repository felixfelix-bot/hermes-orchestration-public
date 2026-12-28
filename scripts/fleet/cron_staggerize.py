#!/usr/bin/env python3
"""cron_staggerize.py — reconcile scheduled-job START TIMES (cron fire-time IaC).

Crontab has no jitter primitive: every entry whose minute field is `*/5`,
`*/10`, `*/15`, `*/30` or a fixed minute fires on the SAME second as all the
others. On a small node that synchronised burst — not any single job — is what
produces the IO stall and swap churn (CobradorWave 2026-10-10: load 25-38 on 4
cores, `/proc/pressure/io` `full avg10` 21%, 67 hermes processes).

This tool rewrites the *command* of each periodic entry so it passes through
`stagger.sh`, which sleeps `sha256(job_identity)[:8] mod window` seconds before
exec'ing. The schedule (`minute hour dom month dow`) is never touched, the job's
cadence is unchanged, and the phase is stable across runs.

Scope is deliberately bounded: only jobs with a period of <= `STAGGER_MAX_PERIOD`
(1 hour) are staggered. Hourly-and-faster entries are the ones that share a
window with each other; a daily/weekly one-shot fires alone and gains nothing
from a delay (a `0 3 * * *` job wrapped with a 300 s window would just make the
03:00 work land at 03:04 for no reason).

Usage:
    cron_staggerize.py --in <crontab|-> [--out <path|->] \
        [--shim /home/x/.hermes/scripts/stagger.sh] [--max-jitter 300] \
        [--dry-run]

Exit status is 0 whether or not anything changed; the count is printed so a
caller (Ansible `changed_when`) can key off it. `--dry-run` prints the plan and
writes nothing.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

# Longest period that still benefits. A job that fires once an hour or faster
# can collide with siblings; a daily one cannot.
STAGGER_MAX_PERIOD = 3600

# Cap on the sleep. Even a 6-hourly job gets at most this much jitter, and the
# worst-case added latency for any job is `min(period // 2, MAX_JITTER)`.
MAX_JITTER = 300

# Marker used for idempotency: any command already routed through a shim named
# `stagger.sh` is left alone, whatever absolute path it uses.
SHIM_MARKER = "stagger.sh"

_INT_RE = re.compile(r"^\d+$")
_STEP_RE = re.compile(r"^(?:\*|\d+(?:-\d+)?)/(\d+)$")
_SCHEDULE_FIELDS = 5


@dataclass(frozen=True)
class Staggered:
    name: str
    window: int
    period: int


def job_offset(name: str, window: int) -> int:
    """Deterministic phase in [0, window) for a job identity.

    sha256 (not `hash()`, which is salted per process) so the value is stable
    across runs and across the shell/python boundary — `stagger.sh` computes the
    same number with `sha256sum | cut -c1-8`.
    """
    if window <= 1:
        return 0
    return int(hashlib.sha256(name.encode()).hexdigest()[:8], 16) % window


def period_seconds(minute: str, hour: str) -> int | None:
    """The job's period in seconds, or None when it cannot be derived.

    Only the shapes that actually appear in fleet crontabs are understood;
    anything else (list fields like `5,10`, names) returns None and the job is
    left untouched rather than guessed at.
    """
    minute = minute.strip()
    hour = hour.strip()

    if minute == "*":
        return 60

    step = _STEP_RE.match(minute)
    if step:
        n = int(step.group(1))
        return 60 * n if n > 0 else None

    if not _INT_RE.match(minute):
        return None

    # Fixed minute: the period comes from the hour field.
    if hour == "*":
        return 3600
    hstep = _STEP_RE.match(hour)
    if hstep:
        n = int(hstep.group(1))
        return 3600 * n if n > 0 else None
    if _INT_RE.match(hour):
        return 86400
    return None


def jitter_window(period: int, max_jitter: int = MAX_JITTER) -> int:
    """Half the period, so cadence is preserved, capped at max_jitter."""
    return max(1, min(period // 2, max_jitter))


def _job_slug(schedule: str, command: str) -> str:
    """A stable, human-recognisable identity for the offset hash.

    Derived from the COMMAND (not the schedule) so that moving a job's minute
    does not move its phase, and prefixed with the script's basename so `ps` and
    the stagger log are readable.
    """
    digest = hashlib.sha256(command.encode()).hexdigest()[:8]
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    base = "job"
    for tok in tokens:
        if "/" in tok and not tok.startswith("-"):
            base = Path(tok).name
            break
    else:
        if tokens:
            base = Path(tokens[0]).name
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)[:40] or "job"
    return f"{base}-{digest}"


def _is_env_or_comment(stripped: str) -> bool:
    if not stripped or stripped.startswith("#"):
        return True
    # crontab environment assignments: `PATH=...`, `SHELL=/bin/bash`, `MAILTO=`.
    head = stripped.split(None, 1)[0]
    return "=" in head and not head.startswith("/")


def staggerize(
    text: str, shim: str, max_jitter: int = MAX_JITTER
) -> tuple[str, int, list[Staggered]]:
    """Route every eligible crontab entry through `shim`. Idempotent.

    Returns (new_text, changed_count, details).
    """
    out: list[str] = []
    details: list[Staggered] = []

    for raw in text.splitlines(keepends=True):
        stripped = raw.strip()
        if _is_env_or_comment(stripped):
            out.append(raw)
            continue

        parts = stripped.split(None, _SCHEDULE_FIELDS)
        if len(parts) < _SCHEDULE_FIELDS + 1:
            out.append(raw)          # not a full cron entry
            continue

        fields = parts[:_SCHEDULE_FIELDS]
        command = parts[_SCHEDULE_FIELDS]
        if command.startswith("#") or SHIM_MARKER in command:
            out.append(raw)          # comment-only entry, or already staggered
            continue
        if fields[2] != "*" or fields[3] != "*" or fields[4] != "*":
            out.append(raw)          # day/month/weekday pinned => one-shot
            continue

        period = period_seconds(fields[0], fields[1])
        if period is None or period > STAGGER_MAX_PERIOD:
            out.append(raw)
            continue

        window = jitter_window(period, max_jitter)
        name = _job_slug(" ".join(fields), command)
        out.append(
            f"{' '.join(fields)} {shim} --name {name} --window {window} -- {command}"
            + ("\n" if raw.endswith("\n") else "")
        )
        details.append(Staggered(name=name, window=window, period=period))

    return "".join(out), len(details), details


# ---------------------------------------------------------------------------
# PHASE mode — spread the FORK, not the payload.
#
# Iteration 1 (window mode) wrapped each job in `stagger.sh`. Measured on
# CobradorWave 2026-10-11 00:39-00:58 it removed the 12-way `bulk-serial.sh`
# flock convoy but RAISED the boundary fork count (65 -> 80), because the shim's
# own `bash`+`sleep` forks in the boundary second: the delay moved the payload,
# never the fork.
#
# Phase mode rewrites the crontab MINUTE field instead. `<start>-59/<step>` is
# plain Vixie/cronie syntax and is byte-equivalent to `*/<step>` when start is 0,
# so a phase-0 job is a no-op and at least one entry per group keeps the
# original cadence. Cost: **zero extra processes.**
# ---------------------------------------------------------------------------

_PHASED_RE = re.compile(r"^(\d+)-59/(\d+)$")
_SHIM_RE = re.compile(r"^(?:\S*/)?stagger\.sh\s+(?:--\w+\s+\S+\s+)*--\s+(.+)$", re.S)


def unwrap_shim(command: str) -> str:
    """Strip an iteration-1 `stagger.sh --name X --window W -- <cmd>` wrapper.

    Phase mode must REPLACE those wrappers, not nest inside them — the node
    already carries 32 of them.
    """
    m = _SHIM_RE.match(command)
    return m.group(1) if m else command


def phase_index(name: str, step: int) -> int:
    """Deterministic phase in [0, step) for a job identity. Pure function."""
    if step <= 1:
        return 0
    return int(hashlib.sha256(name.encode()).hexdigest()[:8], 16) % step


def hourly_minute(command: str) -> int:
    """A stable, non-zero minute in 1..59 derived from the job identity.

    Pure function of the command, so an hourly entry that has already been
    spread re-derives the same minute and the projection stays a fixed point.
    """
    return 1 + int(hashlib.sha256(command.encode()).hexdigest()[8:16], 16) % 59


def phase_minute(minute_field: str, phase: int) -> str:
    """Canonical `<start>-59/N` form of a periodic minute field.

    phase 0 returns `*/N` (which already means 0, N, 2N, ...). Canonicalising
    rather than editing in place is what makes the projection idempotent: an
    input that is already `3-59/5` re-derives `3-59/5`, not `3-59/5` plus
    something else.
    """
    m = _STEP_RE.match(minute_field.strip()) or _PHASED_RE.match(minute_field.strip())
    if not m:
        return minute_field
    step = int(m.group(1) if _STEP_RE.match(minute_field.strip()) else m.group(2))
    if step <= 1 or phase >= step:
        return f"*/{step}" if step > 1 else minute_field
    return f"*/{step}" if phase == 0 else f"{phase}-59/{step}"


def expand_minute_field(field: str) -> list[int]:
    """Resolve a minute field to the concrete minutes it fires on (0-59)."""
    field = field.strip()
    if field == "*":
        return list(range(60))
    m = _STEP_RE.match(field)
    if m:
        step = int(m.group(1))
        start = 0
        if "-" in field.split("/")[0]:
            start = int(field.split("/")[0].split("-")[0])
        return list(range(start, 60, step))
    if _INT_RE.match(field):
        return [int(field)]
    return []


def _minute_group(fields: list[str], command: str) -> tuple[str, int] | None:
    """(kind, step) for a minute field phase mode can spread, else None.

    Already-phased fields (`3-59/5`) are included in their group so that the
    round-robin ranking is identical on every pass — that is what keeps the
    projection a fixed point.
    """
    field = fields[0].strip()
    m = _STEP_RE.match(field) or _PHASED_RE.match(field)
    if m:
        step = int(m.group(1) if _STEP_RE.match(field) else m.group(2))
        # `*/1` == every minute: nothing to spread.
        return ("step", step) if step >= 2 else None
    if _INT_RE.match(field) and fields[1].strip() == "*":
        target = hourly_minute(command)
        # Own minute 0, and own our own output so the second pass is a no-op.
        return ("hourly", 60) if int(field) in (0, target) else None
    return None


def phaseize(text: str) -> tuple[str, int, list[tuple[str, str]]]:
    """Rewrite periodic crontab MINUTE fields to spread the fire second.

    Returns (new_text, managed_count, [(old_field, new_field)]).

    `managed_count` is the number of entries the projector owns (stable across
    runs, so Ansible can key `changed_when` off it), NOT the number of fields
    that happened to differ — a group whose entries all land on phase 0 is
    correctly managed while rewriting nothing.

    Group-aware: entries sharing a period are ranked by digest and assigned
    phases round-robin, which guarantees an even spread regardless of how the
    digests happen to fall.
    """
    out: list[str] = list(text.splitlines(keepends=True))
    parsed: list[dict] = []
    # Every cron entry we can parse, so an iteration-1 `stagger.sh` wrapper can
    # be stripped even from entries phase mode does not own. Once the fire time
    # is owned by the minute field the shim is pure process overhead.
    normalise: list[tuple[int, list[str], str, bool]] = []

    for idx, raw in enumerate(out):
        stripped = raw.strip()
        if _is_env_or_comment(stripped):
            continue
        parts = stripped.split(None, _SCHEDULE_FIELDS)
        if len(parts) < _SCHEDULE_FIELDS + 1:
            continue
        fields = parts[:_SCHEDULE_FIELDS]
        command = unwrap_shim(parts[_SCHEDULE_FIELDS])
        if command.startswith("#"):
            continue
        normalise.append((idx, list(fields), command, raw.endswith("\n")))

        if fields[2] != "*" or fields[3] != "*" or fields[4] != "*":
            continue
        period = period_seconds(fields[0], fields[1])
        if period is None or period > STAGGER_MAX_PERIOD:
            continue
        group = _minute_group(fields, command)
        if group is None:
            continue
        parsed.append({"idx": idx, "fields": list(fields), "command": command,
                       "group": group, "digest": hashlib.sha256(
                           command.encode()).hexdigest()})

    changed = 0
    details: list[tuple[str, str]] = []
    by_group: dict[tuple[str, int], list[dict]] = {}
    for e in parsed:
        by_group.setdefault(e["group"], []).append(e)

    for (kind, step), entries in sorted(by_group.items(), key=lambda kv: kv[0]):
        entries.sort(key=lambda e: e["digest"])
        for rank, e in enumerate(entries):
            old = e["fields"][0]
            if kind == "step":
                new = phase_minute(old, rank % step)
            else:                        # hourly on :00 -> a stable minute
                new = str(hourly_minute(e["command"]))
            e["fields"][0] = new
            if new != old:
                changed += 1
            details.append((old, new))

    new_minute = {e["idx"]: e["fields"][0] for e in parsed}
    for idx, fields, command, nl in normalise:
        fields[0] = new_minute.get(idx, fields[0])
        out[idx] = " ".join(fields) + " " + command + ("\n" if nl else "")

    return "".join(out), len(details), details


def _read(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    return Path(path).read_text()


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--in", dest="src", default="-",
                    help="crontab file, or - for stdin (default)")
    ap.add_argument("--out", dest="dst", default="-",
                    help="output file, or - for stdout (default)")
    ap.add_argument("--mode", choices=("phase", "window"), default="phase",
                    help="phase = rewrite the MINUTE field (spreads the fork, "
                         "zero extra processes); window = wrap the command in "
                         "stagger.sh (iteration 1, kept for reference)")
    ap.add_argument("--shim", default="/home/fleet/.hermes/scripts/stagger.sh",
                    help="absolute path to stagger.sh as installed on the node")
    ap.add_argument("--max-jitter", type=int, default=MAX_JITTER)
    ap.add_argument("--dry-run", action="store_true",
                    help="print the plan, write nothing")
    args = ap.parse_args(argv)

    src = _read(args.src)
    if args.mode == "phase":
        new, changed, details = phaseize(src)
        for old, new_field in details:
            print(f"  phase minute={old} -> {new_field}")
    else:
        new, changed, details = staggerize(src, args.shim, args.max_jitter)
        for d in sorted(details, key=lambda d: d.name):
            print(f"  stagger name={d.name} period={d.period}s window={d.window}s")
    print(f"{changed} job(s) staggered (mode={args.mode})")
    if args.dry_run:
        return 0
    if args.dst == "-":
        sys.stdout.write(new)
    else:
        Path(args.dst).write_text(new)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
