#!/bin/sh
# coordinator_lease.sh — send a lease request (JSON on stdin) to the primary
# coordinator over the existing SSH trust. The FIPS mesh does not expose the
# coordinator's HTTP port, so this is the transport.
#
# Usage:
#   printf '%s' "$PAYLOAD" | coordinator_lease.sh
#
# Payload: {"board":"...","task_id":"...","tokens":...,"network":"auto",
#           "chain":{"root":"...","task_ids":[...]}}
set -eu
HOST="${COORDINATOR_HOST:-node-f}"
SERVER="${COORDINATOR_SERVER:-http://127.0.0.1:9110}"
exec ssh -o BatchMode=yes -o ConnectTimeout=8 "$HOST" \
  "~/.hermes/scripts/coordinator_client.py lease-json --server $SERVER"
