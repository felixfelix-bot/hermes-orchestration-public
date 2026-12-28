#!/bin/sh
# node-f multi-gateway egress supervisor.
#
#   node-f-egress-supervisor.sh tick [--dry-run]
#   node-f-egress-supervisor.sh status
#
# Probe every physical IPv4 interface that has a default gateway, and keep a
# metric-40 default via the highest-priority path with real egress:
#   wired house LAN 192.0.2.50.x  -> 100
#   Wi-Fi hermes-lan              -> 80
#   other Ethernet                -> 20
#   EnterSSID 192.0.2.2.x         -> 10 (captive portal; probe likely fails)
#
# The supervisor never touches the FIPS /32 pins, table 100, or the other
# default routes. The existing node-f-net-watchdog keeps its metric-50 Wi-Fi
# default as the next fallback.
set -u

STATE=/tmp/node-f-egress.state
CAND=/tmp/node-f-egress.candidates
MODE="${1:-tick}"
DRY=0
[ "${2:-}" = "--dry-run" ] && DRY=1

PROBE_URL="${X280_EGRESS_PROBE_URL:-https://1.1.1.1/cdn-cgi/trace}"
PROBE_IP="${X280_EGRESS_PROBE_IP:-1.1.1.1}"
PROBE_TIMEOUT="${X280_EGRESS_PROBE_TIMEOUT:-6}"
METRIC="${X280_EGRESS_METRIC:-40}"
# 2026-12-12: the new gateway is 192.0.2.1.x (primary); the bench
# link (192.0.2.63.x) is last-resort. 192.0.2.50.x stays the house LAN.
PRIMARY_PREFIX="${X280_EGRESS_PRIMARY_PREFIX:-192.0.2.1.}"
HOUSE_PREFIX="${X280_EGRESS_HOUSE_PREFIX:-192.0.2.50.}"
ENTER_PREFIX="${X280_EGRESS_ENTER_PREFIX:-192.0.2.2.}"
BENCH_PREFIX="${X280_EGRESS_BENCH_PREFIX:-192.0.2.63.}"
WIFI_SSID="${X280_EGRESS_WIFI_SSID:-hermes-lan}"
LOCK=/var/lock/node-f-egress.lock

log() { logger -t node-f-egress -- "$*"; }

candidates() {
	ip -4 -o addr show 2>/dev/null | while read -r _ifindex iface _fam cidr _rest; do
		case "$iface" in
			lo|fips0|tun0|br-*|docker*|veth*|tailscale*|wg*) continue ;;
			enx*|eth*|wlp*) ;;
			*) continue ;;
		esac
		addr=${cidr%/*}
		gw=$(ip route show default dev "$iface" 2>/dev/null | awk '/^default/ {print $3; exit}')
		if [ -z "$gw" ]; then
			# Some adapters (e.g. enx9c's 192.0.2.63.0/24) have a working
			# gateway but no DHCP default route. Derive the .1 gateway for /24.
			case "$cidr" in
				*/24) gw="${addr%.*}.1" ;;
				*) continue ;;
			esac
		fi
		case "$iface" in
			wlp*) prio=80 ;;
			*)
				case "$addr" in
					"${HOUSE_PREFIX}"*) prio=100 ;;
					"${PRIMARY_PREFIX}"*) prio=100 ;;
					"${ENTER_PREFIX}"*) prio=10 ;;
					"${BENCH_PREFIX}"*) prio=1 ;;
					*) prio=20 ;;
				esac
				;;
		esac
		gw_ok=0
		ping -I "$iface" -c1 -W2 "$gw" >/dev/null 2>&1 && gw_ok=1
		# Probe through this candidate only: a temporary /32 route for the
		# probe target avoids changing the system default while testing an
		# interface that has no default route yet.
		eg=0
		if ip route replace "$PROBE_IP/32" via "$gw" dev "$iface" 2>/dev/null; then
			body=$(curl -k --interface "$iface" -sS -m "$PROBE_TIMEOUT" "$PROBE_URL" 2>/dev/null)
			printf '%s\n' "$body" | grep -q '^colo=' && eg=1
			ip route del "$PROBE_IP/32" via "$gw" dev "$iface" 2>/dev/null ||
				ip route del "$PROBE_IP/32" 2>/dev/null || true
		fi
		printf '%s %s %s %s %s %s\n' "$prio" "$iface" "$gw" "$addr" "$gw_ok" "$eg"
	done
}

chosen_iface=""
chosen_gw=""
chosen_prio=0
fail_count=0
pending_iface=""
pending_count=0
if [ -r "$STATE" ]; then
	# shellcheck disable=SC1090
	. "$STATE"
fi

save_state() {
	printf 'chosen_iface=%s\nchosen_gw=%s\nchosen_prio=%s\nfail_count=%s\npending_iface=%s\npending_count=%s\n' \
		"$chosen_iface" "$chosen_gw" "$chosen_prio" "$fail_count" "$pending_iface" "$pending_count" \
		> "$STATE.tmp" && mv "$STATE.tmp" "$STATE"
}

print_status() {
	echo "candidates: priority iface gateway address gw_ok egress"
	cat "$CAND" 2>/dev/null || true
	echo "chosen_iface=$chosen_iface chosen_gw=$chosen_gw chosen_prio=$chosen_prio"
	echo "fail_count=$fail_count pending_iface=$pending_iface pending_count=$pending_count"
}

status() {
	# The timer writes $CAND as root. A non-root `status` should read the last
	# probe rather than fail on the root-owned file. Use the tick lock so a
	# status refresh cannot race the timer.
	if [ "$(id -u)" -eq 0 ] && mkdir "$LOCK" 2>/dev/null; then
		candidates > "$CAND.tmp" && mv "$CAND.tmp" "$CAND"
		rmdir "$LOCK" 2>/dev/null || true
	fi
	print_status
}

tick() {
	if ! mkdir "$LOCK" 2>/dev/null; then
		log "another tick is running; skipping"
		exit 0
	fi
	trap 'rmdir "$LOCK" 2>/dev/null' EXIT INT TERM

	candidates > "$CAND.tmp" && mv "$CAND.tmp" "$CAND"
	best=$(awk '$6 == 1' "$CAND" | sort -rn -k1,1 | head -1)

	if [ -z "$best" ]; then
		fail_count=$((fail_count + 1))
		if [ -n "$chosen_iface" ]; then
			if [ "$DRY" = "1" ]; then
				log "DRY: no working egress; would remove metric $METRIC on $chosen_iface"
			else
				ip route del default dev "$chosen_iface" metric "$METRIC" 2>/dev/null || true
				log "no working egress; removed metric $METRIC on $chosen_iface"
			fi
			chosen_iface=""
			chosen_gw=""
			chosen_prio=0
		else
			log "no working egress"
		fi
		pending_iface=""
		pending_count=0
	else
		set -- $best
		best_prio=$1
		best_iface=$2
		best_gw=$3
		best_addr=$4

		do_switch=0
		if [ -z "$chosen_iface" ]; then
			do_switch=1
		elif [ "$chosen_iface" = "$best_iface" ]; then
			fail_count=0
			pending_iface=""
			pending_count=0
		else
			cur_eg=$(awk -v i="$chosen_iface" '$2 == i {print $6; exit}' "$CAND")
			if [ "${cur_eg:-0}" != "1" ]; then
				do_switch=1
			elif [ "$best_prio" -gt "$chosen_prio" ]; then
				if [ "$pending_iface" = "$best_iface" ]; then
					pending_count=$((pending_count + 1))
				else
					pending_iface=$best_iface
					pending_count=1
				fi
				[ "$pending_count" -ge 2 ] && do_switch=1
			else
				fail_count=0
				pending_iface=""
				pending_count=0
			fi
		fi

		if [ "$do_switch" = "1" ]; then
			if [ "$DRY" = "1" ]; then
				log "DRY: would select $best_iface (priority $best_prio) via $best_gw metric $METRIC"
			else
				if [ -n "$chosen_iface" ] && [ "$chosen_iface" != "$best_iface" ]; then
					ip route del default dev "$chosen_iface" metric "$METRIC" 2>/dev/null || true
				fi
				ip route replace default via "$best_gw" dev "$best_iface" metric "$METRIC"
				log "selected $best_iface ($best_addr) via $best_gw metric $METRIC"
				chosen_iface=$best_iface
				chosen_gw=$best_gw
				chosen_prio=$best_prio
				fail_count=0
				pending_iface=""
				pending_count=0
			fi
		fi
	fi

	[ "$DRY" = "1" ] || save_state
	print_status
}

case "$MODE" in
	tick) tick ;;
	status) status ;;
	*)
		echo "usage: $0 tick [--dry-run] | status" >&2
		exit 1
		;;
esac
