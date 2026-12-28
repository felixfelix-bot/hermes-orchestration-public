#!/bin/sh
# coordinator_replica_relay.sh — pull the latest coordinator snapshot from the
# primary and push it to the standbys. Runs on a node that already has SSH keys
# to both the primary and the standbys (node-a), avoiding a new key grant on
# node-f. Uses the existing fleet SSH trust.
set -eu
PRIMARY="${COORDINATOR_PRIMARY_HOST:-node-f}"
REPLICAS="${COORDINATOR_REPLICAS:-node-c node-g}"
REMOTE_PATH="${COORDINATOR_REPLICA_PATH:-~/.hermes/bot/coordinator_replica.db}"
LATEST=$(ssh -o BatchMode=yes -o ConnectTimeout=8 "$PRIMARY" \
  "ls -t ~/.hermes/bot/backups/fleet_coordinator-*.db 2>/dev/null | head -1")
[ -n "$LATEST" ] || exit 0
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
scp -q "$PRIMARY:$LATEST" "$TMP"
for h in $REPLICAS; do
  scp -q "$TMP" "$h:$REMOTE_PATH"
done
