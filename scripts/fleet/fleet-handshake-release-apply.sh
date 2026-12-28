#!/bin/sh
# Cron wrapper (role 59): APPLY the stale fleet-offload handshake sweep.
#
# The plain fleet_handshake_release.py is report-only. A stale `fleet-offload`
# block REGENERATES: the fleet scheduler's orphan path clears `advertised.held`
# without unblocking the card, so the blocked bin refills faster than a one-shot
# sweep clears it (measured 2026-10-09: 394 released, 117 back within hours).
# The bin stays clear only if a guarded sweep runs on a schedule.
#
# The sweep only releases a card with NO live fleet-running heartbeat, NO claim
# within the hold TTL, and NO live worker_pid, and records `hold_denied` so the
# next advertise tick cannot immediately re-hold it — safe to run every tick.
# `--no-artifact` keeps a frequent cron from writing an artifact each run; the
# concise stdout summary is the cron message.
set -u
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/fleet_handshake_release.py" --apply --no-artifact
