#!/usr/bin/env bash
# mt6000_sta_failover_install.sh — install/refresh the 5 GHz STA failover watchdog.
#
# PSKs are read from OpenBao (`secret/fleet/mt6000-sta`) via the operator's
# short-lived bao-exec token; they are never printed or committed. Env
# overrides exist for testing:
#   STARGATE_PSK, C03RAD0R_7A_PSK, PIXEL_9040_PSK
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MT6000_HOST:-192.0.2.50.1}"
KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"
[ -f "$KEY" ] || KEY="$HOME/.ssh/id_ed25519"
BAO_EXEC="${BAO_EXEC:-$HOME/hermes-trust-root/scripts/bao-exec.sh}"
SECRET="${MT6000_STA_SECRET:-secret/fleet/mt6000-sta}"
# radio0 is shared by the hermes-lan AP and the optional 2.4 GHz STA.
# Default: AP-only, so the AP never disappears when fleet is offline.
# Set MT6000_STA24_ENABLED=1 only when a 2.4 GHz upstream is explicitly wanted.
STA24_ENABLED="${MT6000_STA24_ENABLED:-0}"

JUMP="${MT6000_JUMP:-}"
JUMP_ARGS=()
[ -n "$JUMP" ] && JUMP_ARGS=(-J "$JUMP")
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
     -o UserKnownHostsFile=/tmp/fleet-known-hosts "${JUMP_ARGS[@]}" -i "$KEY" "root@$HOST")

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
umask 077

# Resolve PSKs: env first, else OpenBao.
STARGATE_PSK="${STARGATE_PSK:-}"
C03RAD0R_7A_PSK="${C03RAD0R_7A_PSK:-}"
PIXEL_9040_PSK="${PIXEL_9040_PSK:-}"
C03RAD0R_PSK="${C03RAD0R_PSK:-}"
if [ -z "$STARGATE_PSK" ] || [ -z "$C03RAD0R_7A_PSK" ] || [ -z "$PIXEL_9040_PSK" ] || [ -z "$C03RAD0R_PSK" ]; then
  [ -x "$BAO_EXEC" ] || die "no PSKs in env and $BAO_EXEC is not executable"
  say "reading PSKs from OpenBao ($SECRET)"
  "$BAO_EXEC" "bao kv get -format=json $SECRET" >"$TMP/sta.json" 2>/dev/null \
    || die "could not read $SECRET from OpenBao"
  STARGATE_PSK="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["data"]["data"]["stargate_psk"])' "$TMP/sta.json")"
  C03RAD0R_7A_PSK="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["data"]["data"]["fleet_7a_psk"])' "$TMP/sta.json")"
  PIXEL_9040_PSK="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["data"]["data"]["pixel_9040_psk"])' "$TMP/sta.json")"
  C03RAD0R_PSK="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["data"]["data"]["fleet_psk"])' "$TMP/sta.json")"
fi
rm -f "$TMP/sta.json"
for v in STARGATE_PSK C03RAD0R_7A_PSK PIXEL_9040_PSK C03RAD0R_PSK; do
  [ -n "${!v}" ] || die "$v is empty"
done

{
  printf 'StarGate|psk2|%s\n' "$STARGATE_PSK"
  printf 'fleet-7a|psk2|%s\n' "$C03RAD0R_7A_PSK"
  printf 'Pixel_9040|sae-mixed|%s\n' "$PIXEL_9040_PSK"
} >"$TMP/candidates"
chmod 600 "$TMP/candidates"

say "installing watchdog on $HOST"
# The MT6000 dropbear has no sftp-server, so scp fails; stream with cat.
"${SSH[@]}" 'cat > /tmp/hermes-sta-failover' <"$ROOT/scripts/fleet/mt6000_sta_failover.sh"
"${SSH[@]}" 'cat > /tmp/hermes-sta-failover.init' <"$ROOT/scripts/fleet/mt6000_sta_failover.init"
"${SSH[@]}" 'cat > /tmp/hermes-sta-candidates' <"$TMP/candidates"

"${SSH[@]}" '
set -e
mv /tmp/hermes-sta-failover /usr/bin/hermes-sta-failover
chmod 755 /usr/bin/hermes-sta-failover
mv /tmp/hermes-sta-failover.init /etc/init.d/hermes-sta-failover
chmod 755 /etc/init.d/hermes-sta-failover
mv /tmp/hermes-sta-candidates /etc/hermes-sta-candidates
chmod 600 /etc/hermes-sta-candidates
/etc/init.d/hermes-sta-failover enable
/etc/init.d/hermes-sta-failover restart >/dev/null 2>&1 || /etc/init.d/hermes-sta-failover start
sleep 2
echo "service: $(pgrep -f "[h]ermes-sta-failover" | head -1)"
echo "sta sections: $(uci -q show wireless | grep -E "^wireless\.sta[0-9]+\.(ssid|disabled)=" | tr "\n" " ")"
echo "candidates: $(wc -l < /etc/hermes-sta-candidates)"
'
if [ "$STA24_ENABLED" = "1" ]; then
# --- 2.4 GHz upstream: fleet, sharing radio0 with the AP -----------------
# A 2.4 GHz AP and STA must be on the same channel, so move hermes-lan to ch11.
say "configuring the 2.4 GHz upstream (fleet) on radio0/ch11"
printf '%s\n' "$C03RAD0R_PSK" | "${SSH[@]}" '
set -e
IFS= read -r k || true
[ -n "$k" ] || { echo "empty PSK on stdin" >&2; exit 1; }
/etc/init.d/hermes-sta-failover stop >/dev/null 2>&1 || true
uci set wireless.radio0.channel="11"
uci set wireless.sta24=wifi-iface
uci set wireless.sta24.device="radio0"
uci set wireless.sta24.mode="sta"
uci set wireless.sta24.ssid="fleet"
uci set wireless.sta24.encryption="psk2"
uci set wireless.sta24.key="$k"
uci set wireless.sta24.network="wwan24"
uci set wireless.sta24.disabled="0"
uci set network.wwan24=interface
uci set network.wwan24.proto="dhcp"
uci set network.wwan24.metric="14"
uci set network.wwan24.ip4table="14"
uci set network.wwan24.multipath="on"
uci set network.wwan24.defaultroute="0"
uci set network.wwan24.delegate="0"
uci set network.wwan24.peerdns="0"
uci set network.wwan24.qdisc="fq"
uci set openmptcprouter.wwan24=interface
uci set openmptcprouter.wwan24.multipath="on"
uci set openmptcprouter.wwan24.metric="14"
if ! uci -q get firewall.zone_wan.network | tr " " "\n" | grep -qx wwan24; then
  uci add_list firewall.zone_wan.network="wwan24"
fi
uci commit wireless
uci commit network
uci commit openmptcprouter
uci commit firewall
wifi reload >/dev/null 2>&1
sleep 8
ifup wwan24 >/dev/null 2>&1 || true
/etc/init.d/omr-tracker restart >/dev/null 2>&1 || true
sleep 8
echo "sta24: $(uci -q get wireless.sta24.ssid) ch=$(uci -q get wireless.radio0.channel)"
echo "sta24 link: $(iw dev phy0-sta0 link 2>/dev/null | head -1)"
echo "wwan24: $(ip -4 -o addr show wwan24 2>/dev/null | awk "{print \$4}")"
echo "ap: $(iw dev phy0-ap0 info 2>/dev/null | grep -m1 channel)"
/etc/init.d/hermes-sta-failover start >/dev/null 2>&1 || true
'

say "done — 5 GHz watchdog + 2.4 GHz fleet uplink configured"
else
  say "keeping radio0 AP-only (2.4 GHz STA disabled) so hermes-lan always beacons"
  "${SSH[@]}" '
set -e
/etc/init.d/hermes-sta-failover stop >/dev/null 2>&1 || true
if uci -q get wireless.sta24 >/dev/null 2>&1; then
  uci set wireless.sta24.disabled="1"
fi
if uci -q get wireless.ap_lan >/dev/null 2>&1; then
  uci set wireless.ap_lan.disabled="0"
fi
uci set wireless.radio0.channel="11"
uci commit wireless
wifi down radio0 >/dev/null 2>&1 || true
sleep 2
wifi up radio0 >/dev/null 2>&1 || true
sleep 8
/etc/init.d/hermes-sta-failover start >/dev/null 2>&1 || true
echo "ap: $(uci -q get wireless.ap_lan.ssid) ch=$(uci -q get wireless.radio0.channel)"
echo "sta24_disabled: $(uci -q get wireless.sta24.disabled)"
iw dev phy0-ap0 info 2>/dev/null | grep -E "ssid|channel" | head -2
'
  say "done — 5 GHz watchdog + hermes-lan AP-only"
fi
