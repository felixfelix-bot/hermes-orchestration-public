#!/usr/bin/env bash
# stagger.sh — fire-time governor for scheduled jobs.
#
# Sleeps a DETERMINISTIC offset derived from the job's own identity, then execs
# the command. No state, no lock, no clock read, no per-run randomness: the same
# job always lands at the same phase inside its period, so re-runs are stable and
# the behaviour is testable (tests/test_cron_staggerize.py asserts the shell and
# python implementations of the offset agree exactly).
#
# Why: on CobradorWave (4 cores / 7 GiB) ~28 crontab entries share */5, */10,
# */15, */30 and 0 * * * *, so each 5-minute boundary forked all of them in the
# same second. The result was NOT one hog but a burst: load 25-38, swap 7.8/19
# GiB and /proc/pressure/io `full avg10` of 21% (2026-10-10). Spreading the same
# jobs across the slot keeps every job's cadence while flattening the burst.
#
# Usage:
#   stagger.sh --name <identity> --window <seconds> -- <command> [args...]
#   stagger.sh --print-offset --name <identity> --window <seconds>   # for tests
#
#   --name    job identity; the offset is sha256(name)[:8] mod window. Use a
#             value that is STABLE across runs (cron_staggerize.py derives it
#             from the command line) or the phase moves on every re-run.
#   --window  the jitter window in seconds. 0 (or 1) disables the sleep.
#
# STAGGER_LOG=<path> appends one line per fire (observability, optional; a
# failure to write it is never fatal — the job's own exit status is what counts).
set -u

name=""
window=0
print_only=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --name)          name="${2:-}"; shift 2 ;;
        --window)        window="${2:-}"; shift 2 ;;
        --print-offset)  print_only=1;  shift ;;
        --)              shift; break ;;
        *)               break ;;
    esac
done

case "$window" in ''|*[!0-9]*) window=0 ;; esac

offset=0
if [ "$window" -gt 1 ]; then
    # sha256sum prints lowercase hex; cut -c1-8 keeps 32 bits so bash's integer
    # arithmetic cannot overflow. Must stay identical to cron_staggerize.job_offset.
    offset=$(( 16#$(printf '%s' "$name" | sha256sum | cut -c1-8) % window ))
fi

if [ "$print_only" = 1 ]; then
    printf '%s\n' "$offset"
    exit 0
fi

if [ "$#" -eq 0 ]; then
    printf 'stagger.sh: no command given (use: stagger.sh --name X --window N -- <cmd>)\n' >&2
    exit 2
fi

if [ -n "${STAGGER_LOG:-}" ]; then
    printf '%s name=%s window=%s offset=%s cmd=%s\n' \
        "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$window" "$offset" "$1" \
        >>"$STAGGER_LOG" 2>/dev/null || true
fi

if [ "$offset" -gt 0 ]; then
    sleep "$offset"
fi

exec "$@"
