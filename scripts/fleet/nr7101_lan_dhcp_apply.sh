#!/usr/bin/env bash
# nr7101_lan_dhcp_apply.sh — manage the NR7101 LAN DHCP policy.
#
# Default: apply the reservation-only pool from host_vars/mt6000.yml:
#   mt6000_nr7101_lan_dhcp
#
# Why reservation-only: the NR7101 LAN is on the shared 192.0.2.1.0/24 bench
# L2. A wide DHCP pool would hand other devices a default route over the
# metered cellular SIM. The pool is one address, reserved for the MT6000's
# lan3 MAC, so only the MT6000 can lease it.
#
# Usage:
#   NR7101_JUMP="node-c,fleet@node-f" ./scripts/fleet/nr7101_lan_dhcp_apply.sh apply
#   ... remove
#   ... status
#
# Env:
#   NR7101_HOST          default 192.0.2.1.1
#   NR7101_KEY           default ~/.ssh/id_ed25519
#   NR7101_JUMP          optional ssh -J value (e.g. node-c,fleet@node-f)
#   NR7101_KNOWN_HOSTS   default /tmp/nr7101-known-hosts
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${NR7101_HOST:-192.0.2.1.1}"
KEY="${NR7101_KEY:-$HOME/.ssh/id_ed25519}"
KNOWN="${NR7101_KNOWN_HOSTS:-/tmp/nr7101-known-hosts}"
JUMP="${NR7101_JUMP:-}"
ACTION="${1:-apply}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile="$KNOWN")
JUMP_ARGS=()
[ -n "$JUMP" ] && JUMP_ARGS=(-J "$JUMP")
KEY_ARGS=()
[ -f "$KEY" ] && KEY_ARGS=(-i "$KEY")

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -f "$ROOT/host_vars/mt6000.yml" ] || die "host_vars/mt6000.yml not found"

CFG="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
c = doc.get("mt6000_nr7101_lan_dhcp") or {}
print("|".join([
    "1" if c.get("enabled") else "0",
    c.get("interface", "lan"),
    str(c.get("start", 251)),
    str(c.get("limit", 1)),
    c.get("leasetime", "12h"),
    c.get("reservation_name", "mt6000-lan3"),
    c.get("reservation_mac", ""),
    c.get("reservation_ip", ""),
]))
PY
)"
IFS='|' read -r ENABLED IFACE START LIMIT LEASE RES_NAME RES_MAC RES_IP <<EOF
$CFG
EOF
[ -n "$RES_MAC" ] || die "reservation_mac is empty"
[ -n "$RES_IP" ] || die "reservation_ip is empty"

say "NR7101 LAN DHCP: host=$HOST iface=$IFACE enabled=$ENABLED"
say "pool=$START limit=$LIMIT lease=$LEASE reservation=$RES_NAME $RES_MAC -> $RES_IP"

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
{
  printf 'ACTION=%q\n' "$ACTION"
  printf 'NR_IF=%q\n' "$IFACE"
  printf 'NR_START=%q\n' "$START"
  printf 'NR_LIMIT=%q\n' "$LIMIT"
  printf 'NR_LEASE=%q\n' "$LEASE"
  printf 'NR_RES_NAME=%q\n' "$RES_NAME"
  printf 'NR_RES_MAC=%q\n' "$RES_MAC"
  printf 'NR_RES_IP=%q\n' "$RES_IP"
  cat <<'EOS'
set -u
set_if() { _cur="$(uci -q get "$1")"; [ "$_cur" = "$2" ] || uci set "$1=$2"; }
status() {
  echo "-- dhcp.$NR_IF --"
  uci show "dhcp.$NR_IF" 2>/dev/null
  echo "-- dhcp.mt6000_lan3 --"
  uci show dhcp.mt6000_lan3 2>/dev/null || echo "(absent)"
  echo "-- dnsmasq --"
  ps w 2>/dev/null | grep '[d]nsmasq' | head -2
}
case "$ACTION" in
  apply)
    set_if "dhcp.$NR_IF.ignore" "0"
    set_if "dhcp.$NR_IF.dhcpv4" "server"
    set_if "dhcp.$NR_IF.start" "$NR_START"
    set_if "dhcp.$NR_IF.limit" "$NR_LIMIT"
    set_if "dhcp.$NR_IF.leasetime" "$NR_LEASE"
    set_if "dhcp.$NR_IF.ra" "disabled"
    set_if "dhcp.$NR_IF.dhcpv6" "disabled"
    set_if "dhcp.$NR_IF.ndp" "disabled"
    uci set dhcp.mt6000_lan3=host
    set_if "dhcp.mt6000_lan3.name" "$NR_RES_NAME"
    set_if "dhcp.mt6000_lan3.mac" "$NR_RES_MAC"
    set_if "dhcp.mt6000_lan3.ip" "$NR_RES_IP"
    set_if "dhcp.mt6000_lan3.leasetime" "infinite"
    uci commit dhcp
    /etc/init.d/dnsmasq restart >/dev/null 2>&1 || /etc/init.d/dnsmasq reload >/dev/null 2>&1 || true
    sleep 1
    status
    ;;
  remove)
    set_if "dhcp.$NR_IF.ignore" "1"
    set_if "dhcp.$NR_IF.dhcpv4" "disabled"
    set_if "dhcp.$NR_IF.ra" "disabled"
    set_if "dhcp.$NR_IF.dhcpv6" "disabled"
    set_if "dhcp.$NR_IF.ndp" "disabled"
    uci -q delete dhcp.mt6000_lan3
    uci commit dhcp
    /etc/init.d/dnsmasq restart >/dev/null 2>&1 || /etc/init.d/dnsmasq reload >/dev/null 2>&1 || true
    sleep 1
    status
    ;;
  status)
    status
    ;;
  *)
    echo "usage: $0 [apply|remove|status]" >&2
    exit 2
    ;;
esac
EOS
} >"$TMP"

ssh "${SSH_OPTS[@]}" "${JUMP_ARGS[@]}" "${KEY_ARGS[@]}" "root@$HOST" 'sh -s' <"$TMP"
say "done"
