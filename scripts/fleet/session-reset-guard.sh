#!/bin/bash
# session-reset-guard.sh — bounded async job (D-176 fleet enforcement).
#
# Read-only check: page the operator if any live Hermes config on this host has
# an EXPLICIT `session_reset.mode` other than `none` (the 04:00 / 24h context
# wipe). `session_reset.**` is config-as-code desired `none` and high-risk in
# config/policy/risk.json, so `configctl drift --respond` already reverts a
# re-enable on managed nodes; this job is the belt-and-suspenders for nodes
# WITHOUT configctl drift monitoring (worker laptops, VPS leases) and for
# UNDECLARED profiles configctl does not render.
#
# Convention (AGENTS §async): oneshot, resource-niced, idempotent, writes a
# machine-readable artifact (~/.hermes/bot/session_reset_guard.json), escalates
# on non-green, never wakes the LLM (registered as a no_agent cron).
# Runbook: docs/RUNBOOK-session-reset-guard.md.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
PY="$HERMES_HOME/hermes-agent/venv/bin/python"
[[ -x "$PY" ]] || PY="python3"
GUARD="$HERE/session_reset_guard.py"
[[ -f "$GUARD" ]] || GUARD="$HERMES_HOME/scripts/session_reset_guard.py"
BOT="$HERMES_HOME/bot"
mkdir -p "$BOT"

out="$(nice -n 19 ionice -c3 "$PY" "$GUARD" --home "$HERMES_HOME" --check --json 2>/dev/null)"
rc=$?
printf '%s\n' "$out" > "$BOT/session_reset_guard.json"

# Human-readable one-liner to the journal.
"$PY" - "$BOT/session_reset_guard.json" <<'PY' 2>/dev/null || true
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print("session-reset-guard: scanned=%d violations=%d host=%s"
          % (d.get("scanned", 0), len(d.get("offenders", [])),
             __import__("socket").gethostname()))
except Exception as e:
    print("session-reset-guard: artifact unreadable:", e)
PY

if [ "$rc" -ne 0 ]; then
  ALERT="$HERMES_HOME/scripts/operator_alert.py"
  [[ -f "$ALERT" ]] || ALERT="$HERE/operator_alert.py"
  if [[ -f "$ALERT" ]]; then
    msg="AUTOMATIC CONTEXT RESET re-enabled — session_reset.mode != none on $(hostname -s): "
    msg+="$(printf '%s' "$out" | "$PY" -c 'import sys,json; d=json.load(sys.stdin); print(", ".join(o["path"]+" ("+str(o["mode"])+")" for o in d.get("offenders",[])[:5]))' 2>/dev/null)"
    "$PY" "$ALERT" --topic session-reset-guard --cooldown 21600 \
      --tag t=session-reset --text "$msg" || true
  else
    echo "session-reset-guard: no operator_alert.py found ($ALERT)" >&2
  fi
  exit "$rc"
fi
