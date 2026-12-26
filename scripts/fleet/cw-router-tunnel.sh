#!/usr/bin/env bash
# cw-router-tunnel.sh — keep a local forward {host}:9099 -> CobridorWave live router.
#
# Steady-state inference path for node-b: clients use base_url
# http://127.0.0.1:9099, which this tunnel forwards to CW's market router.
# Since fleet P1 (t_d219612e) the far end is the TOKEN-AUTHED LAN share
# sidecar (CW :9098), so node-b holds a share token — not duplicate upstream
# provider keys. Single quota authority: CW's zai_proxy on :9099.
#
# Dial order (default): physical LAN (mDNS, DHCP-proof) -> NetBird overlay
# (survives subnet moves / different sites). Both dial the SAME share port 9098.
# A non-fleet FIPS peer has neither path and sets CW_ROUTER_TARGETS to its
# ordered list (e.g. "node-a.fips"); the reachability probe + ssh dial then
# use those names verbatim. The name MUST be resolvable (an ssh *alias* such as
# `node-a` is not — use `node-a.fips`).
# Auth: Authorization header is added by the hermes client (GLM_API_KEY is
# the share token), so the tunnel needs no credential handling.
#
# See docs/PLAN-live-router-federation.md (D-125) + t_d219612e.
# Peer usage: docs/PLAN-t14-opencode-router-peer.md (role 89).
set -u

KEY="${CW_ROUTER_SSH_KEY:-$HOME/.ssh/laptop_sync}"
# LAN IP is DHCP-dynamic (CW moved .9 -> .33 -> .43); use mDNS so we don't
# hardcode it.
LAN="${CW_ROUTER_LAN:-node-a.local}"
# Fallback = the FIPS mesh name, NOT a NetBird overlay address.
#
# History worth keeping: this variable has been wrong twice. Pre-P1 it pointed at
# a LAN IP, making the "fallback" a duplicate of the primary, so it could never
# save a subnet move. Then it carried the IPv6 ULA (fd97:…), which could never
# dial because node-b's wt0 overlay had no IPv6 address. NetBird is now gone from
# this fleet entirely (node-f does not even have the package installed), so an
# overlay default is a third instance of the same mistake: a fallback that cannot
# answer. A *.fips name follows the peer across address changes and needs no
# third-party overlay — which is the whole point of the mesh.
FIPS="${CW_ROUTER_FIPS:-node-a.fips}"
USER_="${CW_ROUTER_USER:-fleet}"
LOCAL_PORT="${CW_ROUTER_LOCAL_PORT:-9099}"
REMOTE_PORT="${CW_ROUTER_REMOTE_PORT:-9098}"

# Ordered dial targets. Default = LAN -> FIPS. An explicit CW_ROUTER_TARGETS
# (space-separated) overrides it entirely, e.g. a single peer for a test.
if [ -n "${CW_ROUTER_TARGETS:-}" ]; then
  read -r -a TARGETS <<< "${CW_ROUTER_TARGETS}"
else
  TARGETS=("$LAN" "$FIPS")
fi

SSH_OPTS=(
  -N
  -L "127.0.0.1:${LOCAL_PORT}:127.0.0.1:${REMOTE_PORT}"
  -i "$KEY"
  -o ExitOnForwardFailure=yes
  -o ServerAliveInterval=20
  -o ServerAliveCountMax=3
  -o StrictHostKeyChecking=accept-new
  -o UserKnownHostsFile=/dev/null
  -o BatchMode=yes
  -o LogLevel=ERROR
)

log() { echo "[cw-router-tunnel] $*"; }

while true; do
  for host in "${TARGETS[@]}"; do
    if nc -z -w 2 "$host" 22 2>/dev/null; then
      link="target"
      [ "$host" = "$LAN" ] && link="lan"
      [ "$host" = "$FIPS" ] && link="fips"
      case "$host" in *.fips) link="fips" ;; esac
      log "forwarding 127.0.0.1:${LOCAL_PORT} -> ${host}:${REMOTE_PORT} (${link})"
      /usr/bin/ssh "${SSH_OPTS[@]}" "${USER_}@${host}"
      log "ssh to ${host} exited; will retry"
    else
      log "host ${host} unreachable on :22; trying next"
    fi
  done
  sleep 3
done
