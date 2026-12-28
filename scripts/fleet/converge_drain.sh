#!/usr/bin/env bash
# converge_drain.sh — SINGLE OWNER for converge requests (pr/converge-queue;
# hardened in pr/converge-stampede-guard).
#
# Fired by converge-queue.timer (every ~15s). Reads every queued request,
# COALESCES identical (playbook+args) requests, and runs deploy.sh ONCE per
# distinct request with CONVERGE_OWNER=1 (so deploy.sh runs, never re-enqueues).
# For each signature it publishes a result (results/<sig>.done + .tail) so that
# callers which enqueued-and-waited resolve — including re-requests that the
# idempotence stamp short-circuits (rc=0, tail carries "deploy: no-op:").
#
# Rationale (pr/converge-stampede-guard): a stampede is N callers each running a
# full converge. This owner collapses a burst to 1-2 runs, and the stamp makes a
# request whose origin/master sha is already applied free.
set -u

# Prefer the canonical repos/ clone; legacy ~/hermes-orchestration can be stale.
if [ -d "$HOME/repos/hermes-orchestration/.git" ]; then
    DEFAULT_REPO="$HOME/repos/hermes-orchestration"
else
    DEFAULT_REPO="$HOME/hermes-orchestration"
fi
REPO="${HERMES_ORCH_REPO:-$DEFAULT_REPO}"
QDIR="${CONVERGE_QUEUE_DIR:-$HOME/.hermes/state/converge-queue}"
RESULTS="$QDIR/results"
LOCK_DIR="$HOME/.hermes/state"
LOCK="$LOCK_DIR/converge-drain.lock"
LOG="$HOME/.hermes/logs/converge-queue.log"
METRICS="$QDIR/metrics.json"
QUIET_S="${CONVERGE_QUIET_S:-3}"
MAX_S="${CONVERGE_DRAIN_MAX_S:-3600}"
mkdir -p "$QDIR" "$RESULTS" "$LOCK_DIR" "$(dirname "$LOG")"

log() { echo "[$(date -Is)] $*" | tee -a "$LOG"; }

# Single owner: two drains must never overlap.
exec 8>"$LOCK"
flock -n 8 || { log "drain already running — exit"; exit 0; }

sig_of() { printf '%s\037' "$@" | sha256sum | awk '{print $1}'; }

publish_result() { # <sig> <rc> <tail-file>
  printf 'ts=%s\nrc=%s\n' "$(date +%s%N)" "$2" > "$RESULTS/$1.done"
  cp -f "$3" "$RESULTS/$1.tail" 2>/dev/null || : > "$RESULTS/$1.tail"
}

DRAIN_RAN=0
drain_once() { # 0 = processed >=1 request; 1 = spool was empty
  local staging; staging="$(mktemp -d)"
  shopt -s nullglob
  local files=("$QDIR"/*.req)
  if [ "${#files[@]}" -eq 0 ]; then rm -rf "$staging"; return 1; fi
  mv "$QDIR"/*.req "$staging"/ 2>/dev/null || true

  declare -A seen=()
  local ran=0 deadline; deadline=$(( $(date +%s) + MAX_S ))
  local f argv sig tail rc
  for f in "$staging"/*.req; do
    [ -e "$f" ] || continue
    mapfile -t argv < "$f"
    [ "${#argv[@]}" -ge 1 ] || { rm -f "$f"; continue; }
    sig="$(sig_of "${argv[@]}")"
    if [ -n "${seen[$sig]:-}" ]; then rm -f "$f"; continue; fi
    seen[$sig]=1
    if [ "$ran" -gt 0 ] && [ "$(date +%s)" -ge "$deadline" ]; then
      # Budget hit — requeue the unprocessed rest and stop. Running late beats
      # dropping requests; the stamp makes the next pass cheap.
      mv "$f" "$QDIR/" 2>/dev/null || true
      continue
    fi
    log "apply: ${argv[*]}"
    tail="$(mktemp)"
    ( cd "$REPO" && CONVERGE_OWNER=1 DEPLOY_LOCK_WAIT="${DEPLOY_LOCK_WAIT:-1800}" \
        ./scripts/deploy.sh "${argv[@]}" ) >"$tail" 2>&1
    rc=$?
    publish_result "$sig" "$rc" "$tail"
    if [ "$rc" -eq 0 ]; then
      if grep -q "deploy: no-op:" "$tail"; then log "ok (no-op): ${argv[*]}"; else log "ok: ${argv[*]}"; fi
    else
      log "FAILED (rc=$rc): ${argv[*]}"
    fi
    rm -f "$tail" "$f"
    ran=$((ran+1))
  done
  rm -rf "$staging"
  DRAIN_RAN=$((DRAIN_RAN + ran))
  [ "$ran" -gt 0 ]
}

# Debounce only when there is work (empty ticks stay instant): absorb a burst
# that landed right as the timer fired.
shopt -s nullglob
pending=("$QDIR"/*.req)
[ "${#pending[@]}" -eq 0 ] && exit 0
[ "$QUIET_S" -gt 0 ] && sleep "$QUIET_S"

START=$(date +%s)
for _ in 1 2 3 4 5 6 7 8 9 10; do
  drain_once || break
done

printf '{"ts": %s, "runs": %s, "wall_s": %s}\n' \
  "$(date +%s)" "$DRAIN_RAN" "$(( $(date +%s) - START ))" > "$METRICS"
[ "$DRAIN_RAN" -gt 0 ] && log "drain complete: $DRAIN_RAN run(s), $(( $(date +%s) - START ))s"
exit 0
