#!/usr/bin/env bash
# state_db_swap.sh — WAL-safe offline swap of a recovered state.db.
#
# Generalises the 2026-10-08 CobradorWave incident manual swap. It is safe to
# start from *inside* the gateway because, when run by the
# `hermes-state-swap.service` unit, it lives in its own cgroup: stopping the
# gateway does not kill this script.
#
# Usage:
#   state_db_swap.sh --arm <recovered-db>   # record a pending swap
#   state_db_swap.sh --pending              # run the recorded swap
#   state_db_swap.sh <recovered-db>         # run now
#
# Env overrides: STATE_DB, HERMES_HOME, HERMES_GATEWAY_UNIT.
set -uo pipefail
export LC_ALL=C LANG=C
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"

HERMES="${HERMES_HOME:-$HOME/.hermes}"
DB="${STATE_DB:-$HERMES/profiles/manager/state.db}"
PENDING="$HERMES/bot/state_db_swap.path"
LOG="$HERMES/bot/state_db_swap.log"
QDIR="$HERMES/quarantine-orches"
GATEWAY="${HERMES_GATEWAY_UNIT:-hermes-gateway}"

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }

mode="${1:-}"
case "$mode" in
  --arm)
    [ -n "${2:-}" ] || { echo "usage: $0 --arm <recovered-db>"; exit 2; }
    mkdir -p "$(dirname "$PENDING")"
    printf '%s\n' "$2" > "$PENDING"
    echo "armed: $2"
    exit 0
    ;;
  --pending) REC="$(cat "$PENDING" 2>/dev/null || true)" ;;
  "" ) echo "usage: $0 <recovered-db> | --arm <db> | --pending"; exit 2 ;;
  *) REC="$mode" ;;
esac

exec >>"$LOG" 2>&1
log "=== swap start (rec=${REC:-<none>}) ==="
if [ -z "${REC:-}" ] || [ ! -s "$REC" ]; then
  log "FATAL: recovered db missing: '${REC:-}'"
  exit 1
fi

log "stopping $GATEWAY"
systemctl --user stop "$GATEWAY" || true
for _ in $(seq 1 40); do systemctl --user is-active --quiet "$GATEWAY" || break; sleep 1; done
if systemctl --user is-active --quiet "$GATEWAY"; then
  log "WARN: gateway still active; masking for the window"
  systemctl --user mask --runtime "$GATEWAY" || true
  systemctl --user stop "$GATEWAY" || true
  sleep 2
fi

QC="$(sqlite3 -readonly "$REC" 'PRAGMA quick_check;' 2>&1 | head -1)"
log "recovered quick_check: $QC"
if [ "$QC" != "ok" ]; then
  log "ABORT: recovered copy not integrity-clean; live DB untouched"
  systemctl --user unmask "$GATEWAY" 2>/dev/null || true
  systemctl --user start "$GATEWAY" 2>/dev/null || true
  exit 2
fi

TS="$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$QDIR"
log "quarantining corrupt live DB -> $QDIR/state.db.corrupt-swapped-$TS"
mv -f "$DB" "$QDIR/state.db.corrupt-swapped-$TS"
cp -f "$REC" "$DB"
chmod 600 "$DB"
rm -f "$DB-journal" "$DB-wal" "$DB-shm"

log "clearing ESTOP + dispatch freeze"
rm -f "$HERMES/ESTOP" "$HERMES/bot/.dispatch_frozen" "$PENDING"

log "starting $GATEWAY"
systemctl --user unmask "$GATEWAY" 2>/dev/null || true
systemctl --user start "$GATEWAY"
sleep 8
LQC="$(sqlite3 -readonly "$DB" 'PRAGMA quick_check;' 2>&1 | head -1)"
log "live quick_check: $LQC; gateway=$(systemctl --user is-active "$GATEWAY")"

if [ "$LQC" != "ok" ]; then
  log "ROLLBACK: live DB not clean after swap; restoring quarantined DB"
  systemctl --user stop "$GATEWAY"; sleep 2
  cp -f "$QDIR/state.db.corrupt-swapped-$TS" "$DB"
  chmod 600 "$DB"
  systemctl --user start "$GATEWAY"
  log "rolled back (DB still corrupt; operator repair needed)"
  exit 3
fi

log "=== swap complete (quarantine $QDIR/state.db.corrupt-swapped-$TS) ==="
