#!/usr/bin/env bash
# t14_lan_onboard.sh — put T14 directly on the 192.0.2.50.0/24 LAN.
#
# Runs on T14 (NetworkManager). Wired is preferred: it keeps the current WiFi
# internet path and avoids dropping the operator session. WiFi via hermes-lan is
# the cable-free fallback. Nothing is activated unless --activate-* is passed.
#
# Usage:
#   ./t14_lan_onboard.sh --status
#   ./t14_lan_onboard.sh --wired
#   ./t14_lan_onboard.sh --wired --activate-wired
#   ./t14_lan_onboard.sh --wifi
#   ./t14_lan_onboard.sh --wifi --activate-wifi
set -euo pipefail

WIRED_PROFILE="${T14_WIRED_PROFILE:-netplan-enp0s31f6}"
WIFI_PROFILE="${T14_WIFI_PROFILE:-hermes-lan}"
LAN_IFACE="${T14_LAN_IFACE:-enp0s31f6}"

say() { printf '==> %s\n' "$*"; }

status() {
  echo "interfaces:"
  ip -br -4 addr show 2>/dev/null | grep -vE '^(lo|docker|br-|veth|virbr|lxdbr|fips|tun|wg|wt)'
  echo
  echo "routes:"
  ip route | head -8
  echo
  echo "profiles:"
  nmcli -t -f NAME,DEVICE,TYPE,STATE connection show 2>/dev/null | grep -E "$WIRED_PROFILE|$WIFI_PROFILE|EnterSSID" || true
  echo
  echo "wired carrier: $(cat "/sys/class/net/$LAN_IFACE/carrier" 2>/dev/null || echo n/a)"
  echo "hermes-lan visible: $(nmcli -t -f SSID device wifi list 2>/dev/null | grep -cx "$WIFI_PROFILE" || true)"
  if ip -4 -o addr show 2>/dev/null | grep -q '192\.168\.50\.'; then
    echo "LAN: yes"
    ip -4 -o addr show 2>/dev/null | grep '192\.168\.50\.'
  else
    echo "LAN: no"
  fi
}

wired() {
  say "configuring $WIRED_PROFILE for DHCP on $LAN_IFACE"
  nmcli connection modify "$WIRED_PROFILE" ipv4.method auto
  nmcli connection modify "$WIRED_PROFILE" ipv4.dns-search lan
  nmcli connection modify "$WIRED_PROFILE" connection.autoconnect yes
  nmcli -f ipv4.method,ipv4.dns-search,connection.autoconnect connection show "$WIRED_PROFILE"
  if [ "${ACTIVATE_WIRED:-0}" = "1" ]; then
    say "activating the wired profile"
    nmcli connection up "$WIRED_PROFILE"
  else
    say "wired profile ready; plug the cable into the fleet switch, then run:"
    echo "    nmcli connection up $WIRED_PROFILE"
    echo "    ip route get 192.0.2.50.10"
  fi
}

wifi() {
  say "configuring $WIFI_PROFILE as the preferred LAN WiFi"
  nmcli connection modify "$WIFI_PROFILE" connection.autoconnect-priority 10
  nmcli connection modify "$WIFI_PROFILE" ipv4.dns-search lan
  nmcli -f connection.autoconnect-priority,ipv4.dns-search connection show "$WIFI_PROFILE"
  if [ "${ACTIVATE_WIFI:-0}" = "1" ]; then
    say "activating $WIFI_PROFILE (this briefly drops the current WiFi)"
    nmcli connection up "$WIFI_PROFILE"
  else
    say "WiFi profile ready; connect when you can accept a brief WiFi drop:"
    echo "    nmcli connection up $WIFI_PROFILE"
    echo "    ip route get 192.0.2.50.10"
  fi
}

ACTIVATE_WIRED=0
ACTIVATE_WIFI=0
DO_WIRED=0
DO_WIFI=0
DO_STATUS=0
[ "$#" -gt 0 ] || { echo "usage: $0 [--status] [--wired] [--wifi] [--activate-wired] [--activate-wifi]" >&2; exit 2; }
for arg in "$@"; do
  case "$arg" in
    --status) DO_STATUS=1 ;;
    --wired) DO_WIRED=1 ;;
    --wifi) DO_WIFI=1 ;;
    --activate-wired) ACTIVATE_WIRED=1 ;;
    --activate-wifi) ACTIVATE_WIFI=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

[ "$DO_STATUS" = 1 ] && status
[ "$DO_WIRED" = 1 ] && wired
[ "$DO_WIFI" = 1 ] && wifi

if [ "$DO_STATUS" = 0 ] && [ "$DO_WIRED" = 0 ] && [ "$DO_WIFI" = 0 ]; then
  echo "nothing to do; pass --status, --wired or --wifi" >&2
  exit 2
fi

cat <<'EOF'

Expected after connecting:
  ip -br -4 a show enp0s31f6      -> 192.0.2.50.161  (wired)
  ip -br -4 a show wlp0s20f3      -> 192.0.2.50.160  (hermes-lan WiFi)
  ip route get 192.0.2.50.10      -> dev enp0s31f6 / wlp0s20f3 (direct)
  ping node-f.lan
  ssh root@192.0.2.50.1           -> direct, no node-a jump
  resolvectl query node-a.lan
EOF
