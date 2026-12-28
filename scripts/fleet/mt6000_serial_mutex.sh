#!/usr/bin/env bash
# Serialize any MT6000 serial/flash operation across agent contexts.
# Run this on node-f (where /dev/ttyUSB0 lives), wrapping one serial command:
#   ./scripts/fleet/mt6000_serial_mutex.sh screen ...
set -euo pipefail
LOCK="${MT6000_LOCK:-/run/lock/hermes-mt6000-serial.lock}"
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "MT6000 serial mutex is held: $LOCK" >&2
  exit 75
fi
if [ "$#" -eq 0 ]; then
  echo "usage: $0 <command> [args...]" >&2
  exit 64
fi
exec "$@"
