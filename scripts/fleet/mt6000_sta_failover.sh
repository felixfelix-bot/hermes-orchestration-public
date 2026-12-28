#!/bin/sh
# hermes-sta-failover — keep the 5 GHz station on a working AP.
#
# Candidates live in /etc/hermes-sta-candidates (0600), one per line:
#     ssid|encryption|psk
#
# Order is the failover order; the script switches when the current AP is not
# associated or its gateway is unreachable, and keeps retrying from the top.
# The wired WAN (lan3/EnterSSID) is untouched, so the fleet stays online.

CAND="${HERMES_STA_CANDIDATES:-/etc/hermes-sta-candidates}"
IFACE="${HERMES_STA_IFACE:-phy1-sta0}"
INTERVAL="${HERMES_STA_INTERVAL:-30}"
RADIO="${HERMES_STA_RADIO:-radio1}"
# The UCI section name is not stable: the live MT6000 uses sta5 for the 5 GHz
# STA while older installs used sta1. Editing a hardcoded section silently
# creates a second STA on the same radio instead of switching the live one.
STA_SECTION="${HERMES_STA_SECTION:-}"
BACKOFF="${HERMES_STA_BACKOFF:-300}"
LINK_WAIT="${HERMES_STA_LINK_WAIT:-20}"
CHECK_URL="${HERMES_STA_CHECK_URL:-http://connectivitycheck.gstatic.com/generate_204}"
SETTLE="${HERMES_STA_SETTLE:-20}"
TAG="hermes-sta"
FAILS=0
ALLFAIL=0

log() { logger -t "$TAG" "$*" 2>/dev/null; echo "$TAG: $*"; }

link_ok() {
  iw dev "$IFACE" link 2>/dev/null | grep -q '^Connected to'
}

sta_ip() {
  ip -4 -o addr show dev "$IFACE" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1
}

# Real internet check bound to the STA address, so the wired WAN cannot mask a
# broken WiFi path. Many hotspots drop ICMP but route HTTP, so try HTTP first
# and fall back to ICMP.
sta_ok() {
  link_ok || return 1
  ip4="$(sta_ip)"
  [ -n "$ip4" ] || return 1
  code="$(curl -4 -sS -m 8 --interface "$ip4" -o /dev/null -w '%{http_code}' "$CHECK_URL" 2>/dev/null)"
  if [ "$code" = "204" ] || [ "$code" = "200" ]; then
    return 0
  fi
  ping -c1 -W2 -I "$ip4" 1.1.1.1 >/dev/null 2>&1
}

cur_ssid() { uci -q get "wireless.$SEC.ssid" 2>/dev/null; }

# Find the live STA section on the managed radio. Prefer an explicit override.
sta_section() {
  [ -n "$STA_SECTION" ] && { printf '%s\n' "$STA_SECTION"; return; }
  for s in $(uci -q show wireless 2>/dev/null | sed -n 's/^wireless\.\(sta[0-9][0-9]*\)\.device=.*/\1/p'); do
    [ "$(uci -q get "wireless.$s.device")" = "$RADIO" ] && { printf '%s\n' "$s"; return; }
  done
}

wait_link() {
  i=0
  while [ "$i" -lt "$LINK_WAIT" ]; do
    link_ok && return 0
    sleep 2
    i=$((i + 1))
  done
  return 1
}

wait_dhcp() {
  i=0
  while [ "$i" -lt 20 ]; do
    ip -4 -o addr show "$IFACE" 2>/dev/null | grep -q 'inet ' && return 0
    sleep 2
    i=$((i + 1))
  done
  return 1
}

apply_candidate() {
  ssid="$1"; enc="$2"; psk="$3"
  log "switching $SEC to $ssid ($enc)"
  uci set "wireless.$SEC.ssid=$ssid"
  uci set "wireless.$SEC.encryption=$enc"
  uci set "wireless.$SEC.key=$psk"
  uci set "wireless.$SEC.disabled=0"
  uci commit wireless
  # Bounce only the STA radio; the hermes-lan AP lives on radio0 and must stay up.
  wifi down "$RADIO" >/dev/null 2>&1
  sleep 2
  wifi up "$RADIO" >/dev/null 2>&1
  sleep 4
  if ! wait_link; then
    log "no association to $ssid after ${LINK_WAIT}s"
    return 1
  fi
  ifup wwan >/dev/null 2>&1
  wait_dhcp
}

sleep 10
N="$(grep -c . "$CAND" 2>/dev/null || echo 0)"
[ "$N" -gt 0 ] || { log "no candidates in $CAND"; exit 1; }
SEC="$(sta_section)"
if [ -n "$SEC" ]; then
  log "starting with $N candidates on $IFACE (section $SEC)"
else
  SEC=sta1
  log "starting with $N candidates on $IFACE (no section found; default $SEC)"
fi

while true; do
  if sta_ok; then
    FAILS=0
    sleep "$INTERVAL"
    continue
  fi
  FAILS=$((FAILS + 1))
  if [ "$FAILS" -lt 2 ]; then
    sleep 10
    continue
  fi

  current="$(cur_ssid)"
  idx=0
  i=1
  while [ "$i" -le "$N" ]; do
    line="$(sed -n "${i}p" "$CAND")"
    [ "$(printf '%s' "$line" | cut -d'|' -f1)" = "$current" ] && idx="$i"
    i=$((i + 1))
  done
  next=$((idx % N + 1))
  line="$(sed -n "${next}p" "$CAND")"

  apply_candidate "$(printf '%s' "$line" | cut -d'|' -f1)" \
                  "$(printf '%s' "$line" | cut -d'|' -f2)" \
                  "$(printf '%s' "$line" | cut -d'|' -f3)"

  if sta_ok; then
    log "connected: $(cur_ssid)"
    FAILS=0
    ALLFAIL=0
  else
    log "candidate $(cur_ssid) not usable; will try the next"
    ALLFAIL=$((ALLFAIL + 1))
    if [ "$ALLFAIL" -ge "$N" ]; then
      log "all $N candidates failed; backing off ${BACKOFF}s"
      sleep "$BACKOFF"
      ALLFAIL=0
    fi
  fi
  sleep "$INTERVAL"
done
