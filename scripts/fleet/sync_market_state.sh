#!/usr/bin/env bash
# sync_market_state.sh — replicate the compact market snapshot to the peer (LAN first, NetBird fallback).
#
# Runs on CobradorWave (authority). Pushes ~/.hermes/state/router-market/ to
# DQ05's read-only consumer dir. Same directory is suitable for a Syncthing
# folder if/when that transport is preferred.
#
# See docs/PLAN-live-router-federation.md (D-125).
set -u

SRC="${MARKET_STATE_SRC:-$HOME/.hermes/state/router-market/}"
DEST_DIR=".hermes/state/router-market-ro/node-a/"
USER_="${PEER_USER:-fleet}"
LAN="${PEER_LAN:-192.0.2.2.32}"
NETBIRD="${PEER_NETBIRD:-192.0.2.2.32}"
KEY="${PEER_KEY:-$HOME/.ssh/id_node-b}"

SSH_E="ssh -i $KEY -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5"

host="$LAN"
if ! ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/dev/null -o ConnectTimeout=3 "${USER_}@${LAN}" true 2>/dev/null; then
  host="$NETBIRD"
fi

mkdir -p "$SRC"
rsync -az --no-g -e "$SSH_E" "$SRC" "${USER_}@${host}:${DEST_DIR}" 2>&1
echo "[market-state-sync] pushed to ${USER_}@${host}:${DEST_DIR}"
