#!/bin/bash
# R1 review gate+run. Silent when blocked (no capable lane / quota).
QUOTA_GATE=/home/fleet/.hermes/profiles/manager/scripts/zai-quota-gate.sh
if [ -x "$QUOTA_GATE" ]; then
  bash "$QUOTA_GATE" >/dev/null 2>&1 || exit 0    # quota blocked -> silent
fi
exec python3 /home/fleet/.hermes/profiles/manager/scripts/fleet_console_r1_review.py
