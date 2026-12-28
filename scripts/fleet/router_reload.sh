#!/bin/bash
# router_reload.sh — cooldown-guarded reload of the live router (zai-proxy :9099).
#
# WHY (router flap, 2026-10-09): role 29's `router-reload` handler restarts
# zai-proxy on every converge that changes a router file. When converges run in a
# retry loop (a stuck deploy.sh, or a `for` loop wrapping it), each iteration
# restarts :9099; because zai_proxy takes ~15 s to bind, the port is then DOWN for
# most of each cycle — a self-sustaining flap that also starves the fleet.
#
# This wrapper makes the restart idempotent inside a cooldown window, so no loop,
# cron, or converge storm can restart the router more than once per window.
#
# Contract:
#   * try-restart semantics — a DOWN proxy is left for proxy-watchdog to start;
#     this never races the :9099 bind.
#   * cooldown (ROUTER_RELOAD_COOLDOWN_S, default 180 s) — skip when the router
#     was reloaded more recently than that.
#   * EXIT 0 always — a converge must never fail on the reload.
set -uo pipefail

UNIT="${ROUTER_RELOAD_UNIT:-zai-proxy.service}"
COOLDOWN="${ROUTER_RELOAD_COOLDOWN_S:-180}"
STATE_DIR="${HERMES_HOME:-$HOME/.hermes}/bot"
STATE="$STATE_DIR/.router_reload_last"
now="$(date +%s)"

case "$COOLDOWN" in ''|*[!0-9]*) COOLDOWN=180 ;; esac

if ! systemctl --user is-active "$UNIT" >/dev/null 2>&1; then
    echo "router_reload: $UNIT not active — leaving it to proxy-watchdog"
    exit 0
fi

last="$(cat "$STATE" 2>/dev/null || echo 0)"
case "$last" in ''|*[!0-9]*) last=0 ;; esac
if [ "$(( now - last ))" -lt "$COOLDOWN" ]; then
    echo "router_reload: cooldown $(( now - last ))s < ${COOLDOWN}s — skipping restart of $UNIT"
    exit 0
fi

if systemctl --user restart "$UNIT"; then
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    echo "$now" > "$STATE" 2>/dev/null || true
    echo "router_reload: restarted $UNIT"
fi
exit 0
