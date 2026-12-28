#!/bin/sh
# mt6000_omr_verify.remote.sh — assert the live MT6000 OMR client state.
#
# Runs ON the router. Exit 0 only when every check passes; prints one line per
# check so drift is obvious. Read-only.
#
# Expected egress comes from EXPECTED_EGRESS (the OMR server address).

EXPECTED_EGRESS="${EXPECTED_EGRESS:-167.235.218.44}"
# radio0 is shared by the hermes-lan AP and the optional 2.4 GHz STA. When the
# host var disables sta24, the AP must be alone on the radio and beaconing.
EXPECTED_STA24_DISABLED="${EXPECTED_STA24_DISABLED:-1}"
# Opt-in NR7101 cellular WAN (host_vars mt6000_nr7101_wan.enabled).
EXPECTED_NR7101_WAN="${EXPECTED_NR7101_WAN:-0}"
EXPECTED_NR7101_IFACE="${EXPECTED_NR7101_IFACE:-wan3}"
EXPECTED_NR7101_PROTO="${EXPECTED_NR7101_PROTO:-dhcp}"
EXPECTED_WAN4_MULTIPATH="${EXPECTED_WAN4_MULTIPATH:-backup}"
fail=0

ok() { printf 'OK   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; fail=1; }
chk() { _d="$1"; shift; if "$@" >/dev/null 2>&1; then ok "$_d"; else bad "$_d"; fi; }

# --- LAN / DHCP -------------------------------------------------------------
# The live unit keeps the private LAN on `private`/br-private (192.0.2.50.1)
# and the guest AP on `lan`/br-lan (192.0.2.0.1). Older installs used lan/br-lan
# for everything. Pick whichever owns 192.0.2.50.1.
if [ "$(uci -q get network.private.ipaddr)" = "192.0.2.50.1" ]; then
  LAN_NET=private; LAN_BR=br-private; LAN_DHCP=private
else
  LAN_NET=lan; LAN_BR=br-lan; LAN_DHCP=lan
fi
chk "LAN uci address is 192.0.2.50.1 ($LAN_NET)" \
  sh -c "[ \"\$(uci -q get network.$LAN_NET.ipaddr)\" = \"192.0.2.50.1\" ]"
chk "LAN carries 192.0.2.50.1/24 ($LAN_BR or eth1)" \
  sh -c "ip -4 addr show $LAN_BR 2>/dev/null | grep -q '192.0.2.50.1/24' || ip -4 addr show eth1 | grep -q '192.0.2.50.1/24'"
chk "DHCP range is .100-.249" \
  sh -c "[ \"\$(uci -q get dhcp.$LAN_DHCP.start)\" = \"100\" ] && [ \"\$(uci -q get dhcp.$LAN_DHCP.limit)\" = \"150\" ]"
chk "LAN DHCP serves at least one lease" \
  sh -c '[ -s /tmp/dhcp.leases ]'

# --- WAN2 (EnterSSID / large switch) ---------------------------------------
if [ "$EXPECTED_NR7101_WAN" = "1" ]; then
  WAN_SKIP="${EXPECTED_NR7101_IFACE#wan}"
  WAN_DESC="non-NR7101 wired WANs are dhcp"
else
  WAN_SKIP=0
  WAN_DESC="all wired WANs are dhcp"
fi
chk "$WAN_DESC" \
  sh -c "for n in 1 2 3 4; do [ \"\$n\" = \"$WAN_SKIP\" ] && continue; [ \"\$(uci -q get network.wan\$n.proto)\" = \"dhcp\" ] || exit 1; done"
chk "at least one wired WAN has an IPv4 address" \
  sh -c 'for d in lan1 lan2 lan3 lan4 lan5; do ip -4 addr show "$d" 2>/dev/null | grep -q "inet " && exit 0; done; exit 1'
chk "at least one wired WAN has a default route" \
  sh -c 'for t in 9 10 11 12; do ip route show table "$t" 2>/dev/null | grep -q "^default" && exit 0; done; exit 1' 

# --- WiFi WANs (5 GHz failover + 2.4 GHz simultaneous) ----------------------
chk "a WiFi STA has an IPv4 address (2.4 or 5 GHz)" \
  sh -c 'for d in phy1-sta0 phy0-sta0; do ip -4 -o addr show "$d" 2>/dev/null | grep -q "inet " && exit 0; done; exit 1'
chk "wwan is in firewall.zone_wan" \
  sh -c "uci -q get firewall.zone_wan.network | tr ' ' '\\n' | grep -qx wwan"
chk "wwan24 is in firewall.zone_wan" \
  sh -c "uci -q get firewall.zone_wan.network | tr ' ' '\\n' | grep -qx wwan24"
chk "MPTCP endpoint on a wired WAN" \
  sh -c "ip -4 mptcp endpoint | grep -Eq 'dev lan[1-5]'"
chk "openmptcprouter wan4 multipath is $EXPECTED_WAN4_MULTIPATH" \
  sh -c "[ \"\$(uci -q get openmptcprouter.wan4.multipath)\" = \"$EXPECTED_WAN4_MULTIPATH\" ]"
if [ "$EXPECTED_WAN4_MULTIPATH" = "on" ]; then
  chk "wired EnterSSID endpoint is not backup" \
    sh -c "ip -4 mptcp endpoint | grep '192.0.2.2.3' | grep -q 'dev lan5' && ! ip -4 mptcp endpoint | grep '192.0.2.2.3' | grep -q 'backup'"
fi
# Require a WiFi endpoint only when OMR considers a WiFi path usable. When an
# external AP has no internet the tracker marks it down and removes the
# endpoint on purpose; that is a degraded-but-healthy state, not drift.
wifista_up=0
for n in wwan wwan24; do
  [ "$(uci -q get "openmptcprouter.$n.state")" = "up" ] && wifista_up=1
done
if [ "$wifista_up" = "1" ]; then
  chk "MPTCP endpoint on a WiFi STA" \
    sh -c "ip -4 mptcp endpoint | grep -Eq 'dev (phy1-sta0|phy0-sta0)'"
else
  ok "MPTCP endpoint on a WiFi STA (skipped: no WiFi STA is up)"
fi
chk "omr-tracker wwan is running" \
  sh -c "ps w | grep -q '[o]mr-tracker wwan'"
chk "omr-tracker wwan24 is running" \
  sh -c "ps w | grep -q '[o]mr-tracker wwan24'"

# --- NR7101 cellular WAN (opt-in) -------------------------------------------
if [ "$EXPECTED_NR7101_WAN" = "1" ]; then
  _if="$EXPECTED_NR7101_IFACE"
  _dev="$EXPECTED_NR7101_DEVICE"
  chk "NR7101 $_if protocol is $EXPECTED_NR7101_PROTO" \
    sh -c "[ \"\$(uci -q get network.$_if.proto)\" = \"$EXPECTED_NR7101_PROTO\" ]"
  if [ "$EXPECTED_NR7101_PROTO" = "dhcp" ]; then
    chk "NR7101 $_if has the reserved lease $EXPECTED_NR7101_IPADDR" \
      sh -c "ip -4 -o addr show $_dev 2>/dev/null | grep -q ' $EXPECTED_NR7101_IPADDR/'"
  else
    chk "NR7101 $_if address is $EXPECTED_NR7101_IPADDR/24" \
      sh -c "[ \"\$(uci -q get network.$_if.ipaddr)\" = \"$EXPECTED_NR7101_IPADDR\" ] && [ \"\$(uci -q get network.$_if.netmask)\" = \"255.255.255.0\" ]"
    chk "NR7101 $_if gateway is $EXPECTED_NR7101_GATEWAY" \
      sh -c "[ \"\$(uci -q get network.$_if.gateway)\" = \"$EXPECTED_NR7101_GATEWAY\" ]"
  fi
  chk "NR7101 table $EXPECTED_NR7101_TABLE has a default via $EXPECTED_NR7101_GATEWAY" \
    sh -c "ip route show table $EXPECTED_NR7101_TABLE 2>/dev/null | grep -q '^default via $EXPECTED_NR7101_GATEWAY'"
  chk "MPTCP endpoint on $_dev" \
    sh -c "ip -4 mptcp endpoint | grep -Eq 'dev $_dev'"
  chk "openmptcprouter $_if is multipath" \
    sh -c "[ \"\$(uci -q get openmptcprouter.$_if.multipath)\" = \"on\" ]"
  chk "NR7101 leg carries traffic" \
    sh -c "ping -I $_dev -c1 -W3 1.1.1.1 >/dev/null 2>&1"
else
  _if="$EXPECTED_NR7101_IFACE"
  if [ "$_if" = "wan3" ]; then
    chk "NR7101 WAN is disabled (wan3 remains DHCP)" \
      sh -c '[ "$(uci -q get network.wan3.proto)" = "dhcp" ]'
  else
    chk "NR7101 WAN is not configured (disabled in host_vars)" \
      sh -c "[ -z \"\$(uci -q get network.$_if)\" ]"
  fi
fi

# --- DNS --------------------------------------------------------------------
chk "unbound forwards to public resolvers" \
  sh -c "grep -q 'hermes: forward public resolvers' /etc/unbound/unbound_ext.conf"
chk "unbound local DNSSEC validation is off" \
  sh -c '[ "$(uci -q get unbound.ub_main.validator)" = "0" ]'
chk "DNS resolves" \
  sh -c 'nslookup example.com >/dev/null 2>&1'

# --- WiFi LAN AP ------------------------------------------------------------
if [ -n "${EXPECTED_AP_SSID:-}" ]; then
  chk "AP uci ssid is $EXPECTED_AP_SSID" \
    sh -c "[ \"\$(uci -q get wireless.ap_lan.ssid)\" = \"$EXPECTED_AP_SSID\" ]"
  chk "AP interface is up" \
    sh -c "iw dev 2>/dev/null | grep -q 'ssid $EXPECTED_AP_SSID'"
  # A configured SSID is not enough: an AP sharing radio0 with a STA on another
  # channel still exists as an interface but cannot beacon (iw reports no
  # channel and hostapd logs handle_probe_req: send failed).
  chk "AP interface has a real channel (beaconing)" \
    sh -c "iw dev phy0-ap0 info 2>/dev/null | grep -Eq 'channel [1-9][0-9]*'"
  chk "sta24 is disabled (radio0 AP-only)" \
    sh -c "[ \"\$(uci -q get wireless.sta24.disabled)\" = \"$EXPECTED_STA24_DISABLED\" ]"
  chk "AP is bridged into $LAN_NET" \
    sh -c "[ \"\$(uci -q get wireless.ap_lan.network)\" = \"$LAN_NET\" ]"
  chk "LAN bridge $LAN_BR exists" \
    sh -c "[ -d /sys/class/net/$LAN_BR/brif ]"
  chk "$LAN_BR contains eth1" \
    sh -c "ls /sys/class/net/$LAN_BR/brif 2>/dev/null | grep -qx eth1"
  chk "$LAN_BR contains the AP" \
    sh -c "ls /sys/class/net/$LAN_BR/brif 2>/dev/null | grep -q ap"
  chk "$LAN_BR carries 192.0.2.50.1" \
    sh -c "ip -4 addr show $LAN_BR 2>/dev/null | grep -q '192.0.2.50.1/24'"
fi

# --- STA failover watchdog (only if installed) ------------------------------
if [ -x /usr/bin/hermes-sta-failover ]; then
  chk "STA failover watchdog is running" \
    sh -c 'pgrep -f "[h]ermes-sta-failover" >/dev/null'
  chk "STA candidates file is root-only" \
    sh -c '[ "$(stat -c %a /etc/hermes-sta-candidates 2>/dev/null)" = "600" ]'
  chk "an STA uplink is associated (2.4 or 5 GHz)" \
    sh -c "iw dev phy1-sta0 link 2>/dev/null | grep -q '^Connected to' || \
           iw dev phy0-sta0 link 2>/dev/null | grep -q '^Connected to'"
fi

# --- Address pinning / DNS names -------------------------------------------
if [ -n "${EXPECTED_RESERVATIONS:-}" ]; then
  _res_lines="$(printf '%s' "$EXPECTED_RESERVATIONS" | tr ';' '\n')"
  while IFS='|' read -r _n _m _ip; do
    [ -n "$_n" ] || continue
    _sec="hermes_$(printf '%s' "$_n" | tr -c 'a-z0-9_' '_')"
    if [ "$(uci -q get "dhcp.$_sec.ip")" = "$_ip" ]; then
      printf 'OK   reservation %s -> %s\n' "$_n" "$_ip"
    else
      printf 'FAIL reservation %s (want %s)\n' "$_n" "$_ip"
      fail=1
    fi
  done <<EOF
$_res_lines
EOF
  for _n in $(printf '%s' "$EXPECTED_RESERVATIONS" | tr ';' '\n' | cut -d'|' -f1); do
    [ -n "$_n" ] || continue
    if nslookup "$_n.lan" 192.0.2.50.1 >/dev/null 2>&1; then
      printf 'OK   DNS name %s.lan resolves\n' "$_n"
    else
      printf 'FAIL DNS name %s.lan does not resolve\n' "$_n"
      fail=1
    fi
  done
fi

# --- Tunnel -----------------------------------------------------------------
chk "egress is the OMR server ($EXPECTED_EGRESS)" \
  sh -c "[ \"\$(curl -4 -sS -m 12 http://ifconfig.me 2>/dev/null)\" = \"$EXPECTED_EGRESS\" ]"
chk "ICMP works through the tunnel" \
  sh -c 'ping -c 2 -W 3 1.1.1.1 >/dev/null 2>&1'

if [ "$fail" = 0 ]; then
  echo "VERIFY: ok"
else
  echo "VERIFY: fail"
fi
exit "$fail"
