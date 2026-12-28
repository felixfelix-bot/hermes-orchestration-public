#!/bin/sh
# Deferred-continuation tick for the profile that owns the cron store.
#
# Cron resolves this script under <HERMES_HOME>/scripts for the owning profile
# (cron/scheduler.py), so it must live where the job is registered — role
# 59-dispatch-health installs it into {{ hermes_home }}/scripts.
#
# A registered continuation receipt is only valid against a job whose script
# actually invokes `urgency_gate.py tick` (urgency_gate.verify_tick_job). Keep
# the command verbatim; a wrapper that merely "does something similar" makes
# every receipt unarmed.
#
# Interpreter: `ensure_cron` only checks that this file exists, not that its
# interpreter does. A hardcoded /usr/bin/python3 fails silently every tick on a
# venv-only host (deliver=local, so nothing is alerted), so prefer the runtime
# venv next to this profile and fall back to the system interpreter.
set -eu
: "${HERMES_HOME:=$HOME/.hermes}"
PY="$HERMES_HOME/hermes-agent/venv/bin/python"
[ -x "$PY" ] || PY=/usr/bin/python3
exec "$PY" "$HERMES_HOME/scripts/urgency_gate.py" tick
