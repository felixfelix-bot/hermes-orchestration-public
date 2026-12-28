#!/usr/bin/env bash
# e750_ethernet_probe.sh — find a GL-E750 on an isolated Ethernet adapter.
#
# Runs on the host that owns the spare adapter (node-f). The E750 must be cabled
# LAN-to-adapter and must NOT be on the fleet switch (it runs its own DHCP).
#
# Usage:
#   ./e750_ethernet_probe.sh [iface]            # add temp addresses and probe
#   ./e750_ethernet_probe.sh [iface] --cleanup  # remove the temp addresses
set -euo pipefail

IFACE="${1:-enx9c69d3c70689}"
MODE="${2:-probe}"
ADDRS=("192.0.2.1.2/24" "192.0.2.8.2/24")

if [ "$MODE" = "--cleanup" ]; then
  for cidr in "${ADDRS[@]}"; do
    sudo ip addr del "$cidr" dev "$IFACE" 2>/dev/null || true
  done
  echo "removed temporary addresses from $IFACE"
  exit 0
fi

if [ ! -e "/sys/class/net/$IFACE" ]; then
  echo "ERROR: $IFACE does not exist" >&2
  exit 1
fi
carrier="$(cat "/sys/class/net/$IFACE/carrier" 2>/dev/null || echo 0)"
if [ "$carrier" != "1" ]; then
  echo "ERROR: $IFACE has no carrier — cable the E750 LAN into it first" >&2
  exit 1
fi

sudo ip link set "$IFACE" up
for cidr in "${ADDRS[@]}"; do
  sudo ip addr add "$cidr" dev "$IFACE" 2>/dev/null || true
done

echo "adapter $IFACE:"
ip -br -4 a show "$IFACE"

found=0
for ip in 192.0.2.1.1 192.0.2.8.1; do
  if ping -c1 -W2 -I "$IFACE" "$ip" >/dev/null 2>&1; then
    echo "E750 candidate at $ip (ping OK)"
    found=1
    for port in 22 80 443; do
      if timeout 2 bash -c "</dev/tcp/$ip/$port" 2>/dev/null; then
        echo "  port $port open"
      fi
    done
  fi
done
[ "$found" = 1 ] || echo "no E750 answered on 192.0.2.1.1 or 192.0.2.8.1"
echo "arp:"
ip neigh show dev "$IFACE"
