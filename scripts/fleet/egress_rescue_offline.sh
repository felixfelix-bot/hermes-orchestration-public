#!/usr/bin/env bash
# egress_rescue_offline.sh — run the fleet egress rescue while the controller's
# only uplink is the dead gateway LAN.
#
# Switching T14 to EnterSSID-2.4GHz cuts the agent/SSH internet path, so this
# script does the switch, runs discovery + the Ansible rescue, and ALWAYS
# restores the working Pixel/hotspot profile on exit (success, failure, Ctrl-C).
#
# Run it from a local terminal:
#   cd ~/worktrees/fleet-egress-fallback
#   ./scripts/fleet/egress_rescue_offline.sh
#
# Override the dead-LAN SSID with DEAD_SSID=... if it changes.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PROFILES_FILE="${FLEET_WIFI_FALLBACK_PROFILES_FILE:-$HOME/.config/hermes/egress-fallback-profiles.json}"
DEAD_SSID="${DEAD_SSID:-EnterSSID-2.4GHz}"
RESTORE_PROFILES=("Pixel_9040 1" "Pixel_9040" "fleet-7a" "fleet")
LOG="/tmp/egress-offline-$(date +%Y%m%d-%H%M%S).log"

info() { echo "egress-offline: $*" | tee -a "$LOG"; }

restore_uplink() {
  info "restoring the working uplink"
  for profile in "${RESTORE_PROFILES[@]}"; do
    if nmcli -t -f NAME connection show | grep -Fxq "$profile"; then
      if nmcli connection up "$profile" >>"$LOG" 2>&1; then
        info "restored '$profile'"
        return 0
      fi
    fi
  done
  info "WARNING: could not restore automatically; run: nmcli connection up 'Pixel_9040 1'"
  return 1
}

trap 'restore_uplink || true' EXIT INT TERM

[ -s "$PROFILES_FILE" ] || {
  echo "egress-offline: missing profile store: $PROFILES_FILE" >&2
  echo "Run: make egress-profiles" >&2
  exit 2
}

exec > >(tee -a "$LOG") 2>&1
info "log: $LOG"
info "switching to dead-LAN SSID '$DEAD_SSID' (internet will be unavailable)"
nmcli connection up "$DEAD_SSID" || {
  info "failed to activate '$DEAD_SSID'"
  exit 1
}

for _ in $(seq 1 60); do
  if ip -4 -o addr show | grep -q '192\.168\.2\.'; then
    break
  fi
  sleep 1
done
if ! ip -4 -o addr show | grep -q '192\.168\.2\.'; then
  info "no 192.0.2.2.x lease on '$DEAD_SSID'; aborting"
  exit 1
fi

cd "$ROOT"
info "running discovery + rescue"
make egress-fix
info "rescue finished; restoring the working uplink"
