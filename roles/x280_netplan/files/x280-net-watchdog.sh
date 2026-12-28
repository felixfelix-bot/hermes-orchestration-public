#!/bin/sh
# node-f network watchdog — keep the fleet path alive without a human.
#
# 2026-11-04: two failure modes took node-f off the fleet:
#   1. wpa_supplicant selecting a non-fleet SSID (33 saved networks, no
#      priorities) and staying there.
#   2. a Wi-Fi flap flushing the node-g /32 pin, after which FIPS peers fell back
#      to the Ethernet path — but 192.0.2.2.4 is only reachable over Wi-Fi
#      (verified: 2/2 via wlp59s0, 0/2 via enx6c6e).
# Run from node-f-net-watchdog.timer every 60 s. Idempotent.
set -u

DEV="${WIFI_DEV:-wlp59s0}"
ETH="${ETH_DEV:-enx6c6e0750c33b}"
HOME_SSID="${HOME_SSID:-EnterSSID-5GHz}"
ALLOW="${ALLOW_SSIDS:-EnterSSID-5GHz EnterSSID-2.4GHz hermes-lan StarGate}"
WIFI_PEER="${WIFI_PEER:-192.0.2.2.4}"

log() { logger -t node-f-net-watchdog -- "$*"; }

wifi_ssid() { iw dev "$DEV" link 2>/dev/null | sed -n 's/^[[:space:]]*SSID: //p'; }

# --- 1. Wi-Fi: stay on a fleet SSID -----------------------------------------
ssid=$(wifi_ssid)
case " $ALLOW " in
*" ${ssid:-__none__} "*) : ;;
*)
	if wpa_cli -i "$DEV" scan_results 2>/dev/null | grep -q "$HOME_SSID"; then
		id=$(wpa_cli -i "$DEV" list_networks 2>/dev/null |
			awk -v s="$HOME_SSID" '$2 == s { print $1; exit }')
		if [ -n "${id:-}" ]; then
			wpa_cli -i "$DEV" select_network "$id" >/dev/null 2>&1 &&
				log "fleet SSID restore: '${ssid:-none}' -> $HOME_SSID (id=$id)"
		fi
	else
		log "off-fleet SSID '${ssid:-none}' but $HOME_SSID not in scan; leaving as-is"
	fi
	;;
esac

# --- 2. Wi-Fi-only peer pin (FIPS node-g) -------------------------------------
if [ -n "$(wifi_ssid)" ]; then
	if ! ip route get "$WIFI_PEER" 2>/dev/null | grep -q "dev $DEV"; then
		# Delete first: replace would inherit src from the Ethernet route.
		ip route del "$WIFI_PEER/32" 2>/dev/null || true
		ip route replace "$WIFI_PEER/32" dev "$DEV" scope link metric 50 &&
			log "peer pin restore: $WIFI_PEER/32 -> $DEV"
	fi
fi

# --- 3. Wired management path: keep the Ethernet default route --------------
# netplan sets use-routes=false for this NIC, so a default route here is never
# expected (fix 2026-12-14: the old condition was permanently true and forced a
# full DHCP reconfigure every 60 s). Only act when the link is up with no IPv4.
if [ "$(cat /sys/class/net/$ETH/operstate 2>/dev/null)" = up ] &&
   ! ip -4 -o addr show dev "$ETH" 2>/dev/null | grep -q " inet "; then
	log "no IPv4 on $ETH; reconfiguring"
	networkctl reconfigure "$ETH" >/dev/null 2>&1 || true
fi

exit 0
