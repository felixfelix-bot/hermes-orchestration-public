#!/usr/bin/env bash
# cw-router-tunnel.sh — keep a local forward {host}:9099 -> CobridorWave live router.
#
# Steady-state inference path for DQ05: clients use base_url
# http://127.0.0.1:9099, which this tunnel forwards to CW's market router.
# Since fleet P1 (t_d219612e) the far end is the TOKEN-AUTHED LAN share
# sidecar (CW :9098), so DQ05 holds a share token — not duplicate upstream
# provider keys. Single quota authority: CW's zai_proxy on :9099.
#
# Dial order (default): physical LAN (mDNS, DHCP-proof) -> NetBird overlay
# (survives subnet moves / different sites). Both dial the SAME share port 9098.
# A non-fleet FIPS peer has neither path and sets CW_ROUTER_TARGETS to its
# ordered list (e.g. "node-a.fips"); the reachability probe + ssh dial then
# use those names verbatim. The name MUST be resolvable (an ssh *alias* such as
# `node-a` is not — use `node-a.fips`).
# Auth: Authorization header is added by the client (GLM_API_KEY / opencode
# apiKey {file:} is the shared token), so the tunnel needs no credential
# handling. For a FIPS peer, CW_ROUTER_REMOTE_BIND points at the active
# router's fips0 address so the token-authed mesh relay (:9099) gates every
# non-/health request; never point it at 127.0.0.1:9099 of the router host
# (that would expose the unauthenticated loopback proxy).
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
# Where the far-end sshd dials. Default = loopback on the router host (the
# lan-share-sidecar on :9098). A FIPS peer instead points at the active router's
# fips0 ULA ([fd36:…]:9099) so the token-authed router_mesh_relay is the auth
# boundary, not node-f's unauthenticated loopback proxy.
REMOTE_BIND="${CW_ROUTER_REMOTE_BIND:-127.0.0.1}"
# :9099 on the router host is the unauthenticated loopback proxy. A peer may
# only forward that port to the authenticated mesh relay, never loopback.
if [[ "$REMOTE_PORT" == "9099" && ( "$REMOTE_BIND" == "127.0.0.1" || "$REMOTE_BIND" == "::1" || "$REMOTE_BIND" == "[::1]" || "$REMOTE_BIND" == "localhost" ) ]]; then
  echo "[cw-router-tunnel] refusing loopback remote bind on :9099" >&2
  exit 64
fi
if [[ "$REMOTE_BIND" == *:* ]]; then
  bind="${REMOTE_BIND#\[}"
  bind="${bind%\]}"
  REMOTE_SPEC="[${bind}]:${REMOTE_PORT}"
else
  REMOTE_SPEC="${REMOTE_BIND}:${REMOTE_PORT}"
fi

# Ordered dial targets. Default = LAN -> FIPS. An explicit CW_ROUTER_TARGETS
# (space-separated) overrides it entirely, e.g. a single peer for a test.
if [ -n "${CW_ROUTER_TARGETS:-}" ]; then
  read -r -a TARGETS <<< "${CW_ROUTER_TARGETS}"
else
  TARGETS=("$LAN" "$FIPS")
fi

SSH_BIN="${CW_ROUTER_SSH_BIN:-/usr/bin/ssh}"

SSH_OPTS=(
  -N
  -L "127.0.0.1:${LOCAL_PORT}:${REMOTE_SPEC}"
  -o AddressFamily=any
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
      "$SSH_BIN" "${SSH_OPTS[@]}" "${USER_}@${host}"
      log "ssh to ${host} exited; will retry"
    else
      log "host ${host} unreachable on :22; trying next"
    fi
  done
  sleep 3
done
