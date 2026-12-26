#!/usr/bin/env bash
# bulk-serial.sh — serialize heavy bulk jobs (gh / ansible / kanban / db scans)
# behind ONE advisory lock and run them at low priority, so they never overlap
# each other or a worker build (2026-09-30 incident: 8 concurrent ansible +
# db-health scans + git sync drove load to 50 on 4 cores).
#
# Usage:  bulk-serial.sh <command> [args...]
#
# Environment:
#   BULK_LOCK_NAME    lock file name under $XDG_RUNTIME_DIR (default hermes-bulk.lock)
#   BULK_LOCK_WAIT    seconds to wait for the lock before SKIPPING (default 600)
#   BULK_JOB_NAME     job identity for the skip ledger (default: basename of the cmd;
#                     systemd drop-ins set it explicitly)
#
# !! INVARIANT (2026-10-06 incident) — NEVER wrap a long-running/daemon command. !!
# Wrapping tollgate-watchdog.service (Type=simple, Restart=always, endless loop) in
# this wrapper made it hold /run/user/1001/hermes-bulk.lock FOREVER: for 26h every
# other bulk job waited its 5 min and was skipped (burn collector, exhaustion gate,
# circuit breaker, board export). Before adding a drop-in, check the unit:
#     systemctl --user show -p Type --value <unit>       # oneshot = OK, simple = NO
# And check the lock is not held longer than a job should run:
#     lslocks | grep hermes-bulk ; fuser -v /run/user/$UID/hermes-bulk.lock
#
# -w ${BULK_LOCK_WAIT:-600}: wait up to 10 min for the lock; if a heavy job
#          still holds it, this run is SKIPPED (never queued unboundedly).
#          nice 19 + ionice idle: bulk jobs yield to the gateway and workers.
#
# BULK_LOCK_NAME: the lock file name (default hermes-bulk.lock). A READ-ONLY job
#          that runs long (e.g. the full security scan) should set its own lock
#          (BULK_LOCK_NAME=hermes-bulk-read.lock) so it never starves the
#          mutating bulk jobs on the shared lock (2026-10-07: the 03:00 scan held
#          the shared lock ~42 min and every 5-min bulk job was skipped).
#          Shard by CLASS so a long holder only starves its own class
#          (2026-10-10: hermes-primary-reconcile held the shared lock 587 s and
#          starved the */5 collectors): -git / -db / -serve.
#
# ── P0 skip ledger (2026-10-10 incident) ─────────────────────────────────────
# A skip used to be invisible: `flock -w N` exits 1 on timeout and every drop-in
# carried `SuccessExitStatus=1`, so systemd reported Result=success while
# ExecMainStatus=1 (134 of 527 runs/day silently discarded, 0 journal failures).
# The wrapper now OWNS the timeout: it records
#     <BULK_SKIP_LOG>            one "SKIPPED bulk job=<name> ... reason=lock-timeout"
#     <BULK_SKIP_STATE>/<job>.count      cumulative skips  (the alerting signal)
#     <BULK_SKIP_STATE>/<job>.attempts   cumulative attempts (the denominator)
# and exits 0, so a skip is a *deliberate, observable* outcome rather than a lie.
# The wrapped command's own exit status is still propagated (a real failure).
# Drop-ins must NOT set SuccessExitStatus=1 any more: exit 1 now means the job
# really failed. bulk_lock_tripwire.py alerts on the skip rate.
set -u
uid="$(id -u)"
runtime="${XDG_RUNTIME_DIR:-/run/user/$uid}"
mkdir -p "$runtime" 2>/dev/null || true
lock="$runtime/${BULK_LOCK_NAME:-hermes-bulk.lock}"
wait_s="${BULK_LOCK_WAIT:-600}"

skip_log="${BULK_SKIP_LOG:-$HOME/.hermes/logs/bulk-skips.log}"
skip_dir="${BULK_SKIP_STATE:-$HOME/.local/state/bulk/skips}"
job="${BULK_JOB_NAME:-$(basename "${1:-bulk}")}"

_bump() {  # _bump <file> ; increments an integer counter, tolerating garbage
    local f="$1" c=0
    [ -f "$f" ] && c="$(cat "$f" 2>/dev/null || echo 0)"
    case "$c" in ''|*[!0-9]*) c=0 ;; esac
    printf '%s\n' "$((c + 1))" >"$f" 2>/dev/null || true
}

_attempt() {
    mkdir -p "$skip_dir" 2>/dev/null || true
    _bump "$skip_dir/$job.attempts"
}

record_skip() {  # record_skip <waited_s> <reason>
    local waited="$1" reason="$2" ts
    ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    mkdir -p "$skip_dir" "$(dirname "$skip_log")" 2>/dev/null || true
    printf '%s SKIPPED bulk job=%s lock=%s waited=%ss reason=%s\n' \
        "$ts" "$job" "$(basename "$lock")" "$waited" "$reason" >>"$skip_log" 2>/dev/null || true
    _bump "$skip_dir/$job.count"
    # stdout/stderr land in the journal, so the skip is visible without tailing a file
    printf 'SKIPPED bulk job=%s lock=%s waited=%ss reason=%s\n' \
        "$job" "$(basename "$lock")" "$waited" "$reason" >&2
}

_attempt

# Cron permission gate (default-deny for known heavy jobs). Unknown jobs are
# treated as monitors so existing lines keep working; known heavy jobs need
# headroom and, where policy requires it, an approval. A denial is a
# deliberate, logged skip — not a failure.
CRON_GUARD="${CRON_GUARD:-$HOME/.hermes/scripts/cron_guard.py}"
if [ "${BULK_CRON_GUARD:-1}" = "1" ] && [ -f "$CRON_GUARD" ]; then
    if ! /usr/bin/python3 "$CRON_GUARD" check --job "$job" --class auto \
            --default monitor --command "$*" \
            >>"${BULK_CRON_GUARD_LOG:-$HOME/.hermes/logs/cron_guard_bulk.log}" 2>&1; then
        record_skip 0 "cron-guard-denied"
        exit 0
    fi
fi

# Acquire the lock and run the job under it. `-E 42` makes flock exit 42 *only*
# when the lock was not acquired inside the wait window — distinct from the
# wrapped command's own status (which flock otherwise propagates verbatim). We
# deliberately reserve 42 as "lock timeout" and document it here.
/usr/bin/flock -w "$wait_s" -E 42 "$lock" \
    /usr/bin/nice -n 19 /usr/bin/ionice -c3 "$@"
rc=$?
if [ "$rc" -eq 42 ]; then
    record_skip "$wait_s" "lock-timeout"
    exit 0
fi
exit "$rc"
