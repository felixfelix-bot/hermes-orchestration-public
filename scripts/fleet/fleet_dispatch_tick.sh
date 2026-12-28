#!/usr/bin/env bash
# fleet_dispatch_tick.sh — one resource-gated dispatch tick across owned boards.
#
# Consults the fleet resource gate for a global concurrency budget and dispatches
# ready tasks up to that budget. Inert (and safe) when the budget is 0 or when
# FLEET_BOARDS is empty. Intended to run from fleet-dispatch.timer every 60s.
#
# See docs/PLAN-autonomous-dispatch.md (D-123).
set -u

HERMES="${HERMES_BIN:-$HOME/.hermes/hermes-agent/venv/bin/hermes}"
[ -x "$HERMES" ] || HERMES="$HOME/.local/bin/hermes"
GATE="$HOME/.hermes/bot/resource_gate.py"
BOARDS="${FLEET_BOARDS:-}"
LOG="$HOME/.hermes/logs/fleet-dispatch.log"
mkdir -p "$(dirname "$LOG")"

budget="$(python3 "$GATE" --json 2>/dev/null \
  | python3 -c 'import sys,json;print(json.load(sys.stdin).get("budget",0))' 2>/dev/null)"
case "$budget" in ''|*[!0-9]*) budget=0 ;; esac

ts="$(date -Is)"
if [ "$budget" -le 0 ]; then
  echo "$ts budget=0 skip" >> "$LOG"
  exit 0
fi

rc=0
for board in $BOARDS; do
  "$HERMES" kanban --board "$board" dispatch --max "$budget" >> "$LOG" 2>&1 || rc=$?
done
echo "$ts budget=$budget boards='$BOARDS' rc=$rc" >> "$LOG"
exit 0
