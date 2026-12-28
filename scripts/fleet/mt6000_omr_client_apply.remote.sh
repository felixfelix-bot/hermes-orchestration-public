#!/bin/sh
# mt6000_omr_client_apply.remote.sh — runs ON the MT6000 (OpenMPTCProuter).
#
# Idempotent. Applies the Hermes OMR client configuration:
#   * clock sanity (DNS/DNSSEC needs a correct year)
#   * WAN2 (lan2) as DHCP for the upstream switch
#   * unbound forwarders for LAN DNS
#   * OMR server endpoint + key (keys are later pulled from the server API)
#   * StarGate WiFi STA as an additional WAN
#   * optional NR7101 cellular WAN on lan3 (opt-in)
#
# Secrets arrive as environment variables set by the controller wrapper. This
# file must never contain credentials.
#
# Controller: scripts/fleet/mt6000_omr_client_apply.sh

set -u

OMR_SERVER="${OMR_SERVER:-}"
OMR_SERVER_KEY="${OMR_SERVER_KEY:-}"
STARGATE_SSID="${STARGATE_SSID:-StarGate}"
STARGATE_PSK="${STARGATE_PSK:-}"
STARGATE_RADIO="${STARGATE_RADIO:-radio1}"

say() { echo "==> $*"; }

# --- 1. clock ---------------------------------------------------------------
year="$(date -u +%Y)"
if [ "$year" -lt 2026 ]; then
  say "clock is $year; restarting NTP"
  /etc/init.d/sysntpd restart >/dev/null 2>&1
  sleep 8
  year="$(date -u +%Y)"
  [ "$year" -lt 2026 ] && say "WARN: clock still $year; DNS may fail until NTP syncs"
fi

# --- 2. LAN sanity ----------------------------------------------------------
lan_ip="$(uci -q get network.lan.ipaddr)"
lan_dev="$(uci -q get network.lan.device)"
say "LAN $lan_ip on $lan_dev"

# --- 3. All wired WANs (lan1-lan4) as DHCP clients --------------------------
# Any 1G port may be the upstream; whichever has carrier leases. The OMR
# metrics/tables (9/10/11/12) and device bindings are left untouched.
for _n in 1 2 3 4; do
  uci set network.wan${_n}.proto='dhcp'
  uci -q delete network.wan${_n}.ipaddr
  uci -q delete network.wan${_n}.netmask
  uci -q delete network.wan${_n}.gateway
  uci set network.wan${_n}.peerdns='1'
done
# Wired EnterSSID (wan4/lan5) is an aggregating leg, not backup.
uci set network.wan4.multipath="${MT6000_WAN4_MULTIPATH:-backup}"
uci set openmptcprouter.wan4=interface
uci set openmptcprouter.wan4.multipath="${MT6000_WAN4_MULTIPATH:-backup}"
uci commit network
uci commit openmptcprouter

# --- 4. unbound: forwarders, no local DNSSEC validation ---------------------
# Some upstreams strip DNSSEC records, which makes unbound's recursive
# validation fail with "failed to prime trust anchor" and breaks all LAN DNS.
if ! grep -q 'hermes: forward public resolvers' /etc/unbound/unbound_ext.conf 2>/dev/null; then
  cat >> /etc/unbound/unbound_ext.conf <<'EOF'

# hermes: forward public resolvers
forward-zone:
    name: "."
    forward-addr: 1.1.1.1
    forward-addr: 8.8.8.8
EOF
fi
uci set unbound.ub_main.validator='0'
uci commit unbound

# --- 5. OMR server endpoint -------------------------------------------------
if [ -n "$OMR_SERVER" ]; then
  uci -q delete openmptcprouter.vps.ip
  uci add_list openmptcprouter.vps.ip="$OMR_SERVER"
  uci set openmptcprouter.vps.port='65500'
  uci set openmptcprouter.vps.username='openmptcprouter'
  uci set openmptcprouter.vps.master='1'
  if [ -n "$OMR_SERVER_KEY" ]; then
    uci set openmptcprouter.vps.password="$OMR_SERVER_KEY"
  fi
  uci set openmptcprouter.settings.forceretrieve='1'
  uci commit openmptcprouter
fi

# --- 5b. DHCP reservations + DNS names --------------------------------------
# Clients stay on DHCP; the router pins addresses centrally. Section names are
# prefixed hermes_ so stale entries can be removed without touching OMR's own.
if [ -n "${MT6000_RESERVATIONS:-}" ]; then
  for _sec in $(uci show dhcp 2>/dev/null | sed -n 's/^dhcp\.\(hermes_[a-z0-9_]*\)=host$/\1/p'); do
    uci -q delete "dhcp.$_sec"
  done
  echo "$MT6000_RESERVATIONS" | tr ';' '\n' | while IFS='|' read -r _name _mac _ip; do
    [ -n "$_name" ] || continue
    _sec="hermes_$(printf '%s' "$_name" | tr -c 'a-z0-9_' '_')"
    uci set "dhcp.$_sec=host"
    uci set "dhcp.$_sec.name=$_name"
    uci set "dhcp.$_sec.mac=$_mac"
    uci set "dhcp.$_sec.ip=$_ip"
    uci set "dhcp.$_sec.dns=1"
    uci set "dhcp.$_sec.leasetime=infinite"
  done
  uci set dhcp.lan.domain="${MT6000_DNS_DOMAIN:-lan}"
  uci commit dhcp
fi

# --- 5c. WiFi LAN AP (bridged into the private LAN) -------------------------
# The live MT6000 keeps the private LAN on `private`/br-private (192.0.2.50.1)
# and the guest AP on `lan`/br-lan (192.0.2.0.1). `hermes-lan` belongs on the
# private network; only the legacy `lan` target needs the br-lan bootstrap.
AP_NETWORK="${MT6000_AP_NETWORK:-private}"
if [ -n "${MT6000_AP_SSID:-}" ] && [ -n "${MT6000_AP_PSK:-}" ]; then
  uci set wireless.ap_lan=wifi-iface
  uci set wireless.ap_lan.device="${MT6000_AP_RADIO:-radio0}"
  uci set wireless.ap_lan.mode='ap'
  uci set wireless.ap_lan.ssid="$MT6000_AP_SSID"
  uci set wireless.ap_lan.encryption="${MT6000_AP_ENCRYPTION:-sae-mixed}"
  uci set wireless.ap_lan.key="$MT6000_AP_PSK"
  uci set wireless.ap_lan.network="$AP_NETWORK"
  uci set wireless.ap_lan.isolate="${MT6000_AP_ISOLATE:-0}"
  uci set wireless.ap_lan.disabled='0'
  uci commit wireless

  if [ "$AP_NETWORK" = "lan" ]; then
    # Legacy target: create the LAN bridge so eth1 and the AP share one L2.
    uci set network.br_lan=device
    uci set network.br_lan.name='br-lan'
    uci set network.br_lan.type='bridge'
    uci -q delete network.br_lan.ports
    uci add_list network.br_lan.ports='eth1'
    uci -q delete network.lan.ifname
    uci set network.lan.device='br-lan'
    uci commit network
  fi
fi

# --- 6. StarGate WiFi STA as WAN -------------------------------------------
# Reuse the STA section already bound to the managed radio. Older installs use
# sta1; the live MT6000 uses sta5. Creating a second STA on the same radio
# silently leaves the live path unchanged.
STA_SEC="${MT6000_STA_SECTION:-}"
if [ -z "$STA_SEC" ]; then
  for s in $(uci -q show wireless 2>/dev/null | sed -n 's/^wireless\.\(sta[0-9][0-9]*\)\.device=.*/\1/p'); do
    [ "$(uci -q get "wireless.$s.device")" = "$STARGATE_RADIO" ] && { STA_SEC="$s"; break; }
  done
fi
STA_SEC="${STA_SEC:-sta1}"
if [ -n "$STARGATE_PSK" ]; then
  uci set network.wwan=interface
  uci set network.wwan.proto='dhcp'
  uci set network.wwan.metric='13'
  uci set network.wwan.ip4table='13'
  uci set network.wwan.multipath='on'
  uci set network.wwan.defaultroute='0'
  uci set network.wwan.delegate='0'
  uci set network.wwan.peerdns='0'
  uci set network.wwan.qdisc='fq'
  uci set openmptcprouter.wwan=interface
  uci set openmptcprouter.wwan.multipath='on'
  uci set openmptcprouter.wwan.metric='13'
  uci set wireless.$STA_SEC=wifi-iface
  uci set wireless.$STA_SEC.device="$STARGATE_RADIO"
  uci set wireless.$STA_SEC.mode='sta'
  uci set wireless.$STA_SEC.ssid="$STARGATE_SSID"
  uci set wireless.$STA_SEC.encryption='psk2'
  uci set wireless.$STA_SEC.key="$STARGATE_PSK"
  uci set wireless.$STA_SEC.network='wwan'
  uci set wireless.$STA_SEC.disabled='0'
  uci commit network
  uci commit openmptcprouter
  uci commit wireless

  # OMR's WAN zone lists wan1..wan4 only. Without wwan in the zone, masq and
  # forward rules are missing and the tunnel/ICMP path fails.
  if ! uci -q get firewall.zone_wan.network | tr ' ' '\n' | grep -qx 'wwan'; then
    uci add_list firewall.zone_wan.network='wwan'
    uci commit firewall
  fi
fi

# --- 6b. NR7101 cellular WAN (opt-in) --------------------------------------
# Topology: MT6000 lan3 <-> NR7101 LAN (192.0.2.1.1/24). The NR7101 is a
# routed NAT gateway and keeps its LAN DHCP/RA disabled; the MT6000 gets a
# static address. Any OMR auto-WAN for the port must stay disabled so it cannot claim
# the same port. No kernel or opkg work: the NR7101 is already a working ECM
# gateway with MPTCP built in.
NR_IF="${MT6000_NR7101_INTERFACE:-wan3}"
NR_DEV="${MT6000_NR7101_DEVICE:-lan3}"
if [ "${MT6000_NR7101_WAN_ENABLED:-0}" = "1" ]; then
  say "configuring NR7101 WAN: $NR_IF on $NR_DEV"
  NR_PROTO="${MT6000_NR7101_PROTO:-static}"
  uci set network.$NR_IF=interface
  uci set network.$NR_IF.device="$NR_DEV"
  uci set network.$NR_IF.proto="$NR_PROTO"
  if [ "$NR_PROTO" = "static" ]; then
    uci set network.$NR_IF.ipaddr="${MT6000_NR7101_IPADDR:-192.0.2.1.251}"
    uci set network.$NR_IF.netmask="${MT6000_NR7101_NETMASK:-255.255.255.0}"
    uci set network.$NR_IF.gateway="${MT6000_NR7101_GATEWAY:-192.0.2.1.1}"
    uci set network.$NR_IF.defaultroute='0'
  else
    # The reserved lease supplies the address. Keep defaultroute=0 like the
    # other OMR WANs; OMR's mptcp reload installs the table-11 default from
    # the lease, so netifd must not duplicate it.
    uci -q delete network.$NR_IF.ipaddr
    uci -q delete network.$NR_IF.netmask
    uci -q delete network.$NR_IF.gateway
    uci set network.$NR_IF.defaultroute="${MT6000_NR7101_DEFAULTROUTE:-0}"
  fi
  uci set network.$NR_IF.metric="${MT6000_NR7101_METRIC:-11}"
  uci set network.$NR_IF.ip4table="${MT6000_NR7101_TABLE:-11}"
  uci set network.$NR_IF.peerdns='0'
  uci set network.$NR_IF.delegate='0'
  uci set network.$NR_IF.multipath="${MT6000_NR7101_MULTIPATH:-on}"
  uci set network.$NR_IF.disabled='0'
  # Keep OMR's auto-WAN for the same port off; two interfaces would fight.
  NR_AUTO="wan_auto_${NR_DEV}"
  if uci -q get "network.$NR_AUTO" >/dev/null 2>&1; then
    uci set "network.$NR_AUTO.disabled='1'"
  fi
  uci set openmptcprouter.$NR_IF=interface
  uci set openmptcprouter.$NR_IF.multipath="${MT6000_NR7101_MULTIPATH:-on}"
  uci set openmptcprouter.$NR_IF.metric="${MT6000_NR7101_METRIC:-11}"
  uci commit network
  uci commit openmptcprouter
  if ! uci -q get firewall.zone_wan.network | tr ' ' '\n' | grep -qx "$NR_IF"; then
    uci add_list firewall.zone_wan.network="$NR_IF"
    uci commit firewall
  fi
elif [ "${MT6000_NR7101_WAN_REMOVE:-0}" = "1" ]; then
  say "removing NR7101 WAN: $NR_IF"
  case "$NR_IF" in
    wan3)
      # lan3 was an unused DHCP WAN before the NR7101. Restore that state
      # instead of deleting a slot the rest of the config expects.
      uci set network.wan3.proto='dhcp'
      uci -q delete network.wan3.ipaddr
      uci -q delete network.wan3.netmask
      uci -q delete network.wan3.gateway
      uci set network.wan3.metric='11'
      uci set network.wan3.ip4table='11'
      uci set network.wan3.defaultroute='0'
      uci set network.wan3.peerdns='0'
      uci set network.wan3.delegate='0'
      uci set openmptcprouter.wan3.multipath='backup'
      uci set openmptcprouter.wan3.metric='11'
      ;;
    *)
      uci -q delete network.$NR_IF
      uci -q delete openmptcprouter.$NR_IF
      uci -q del_list firewall.zone_wan.network="$NR_IF"
      ;;
  esac
  uci commit network
  uci commit openmptcprouter
  uci commit firewall
fi

# --- 7. apply ---------------------------------------------------------------
/etc/init.d/network reload >/dev/null 2>&1
if [ "${MT6000_NR7101_WAN_ENABLED:-0}" = "1" ]; then
  # Static interfaces can need an explicit ifup after the reload.
  ifup "$NR_IF" >/dev/null 2>&1 || true
  i=0
  while [ "$i" -lt 20 ]; do
    ip -4 -o addr show "$NR_DEV" 2>/dev/null | grep -q 'inet ' && break
    sleep 2
    i=$((i + 1))
  done
fi
if [ -n "$STARGATE_PSK" ] || [ -n "${MT6000_AP_PSK:-}" ]; then
  wifi reload >/dev/null 2>&1
  sleep 8
  # wifi reload drops the STA; bring the netifd interface back and wait for DHCP.
  ifup wwan >/dev/null 2>&1
  i=0
  while [ "$i" -lt 30 ]; do
    if ip -4 -o addr show phy1-sta0 2>/dev/null | grep -q 'inet '; then break; fi
    sleep 2
    i=$((i + 1))
  done
fi
if [ -n "${MT6000_AP_PSK:-}" ]; then
  _apif="$(iw dev 2>/dev/null | sed -n "s/^\s*Interface \(.*\)$/\1/p" | while read -r _i; do
      iw dev "$_i" info 2>/dev/null | grep -q "ssid $MT6000_AP_SSID" && echo "$_i" && break
    done)"
  case "$_apif" in
    *ap*) echo "AP interface: $_apif" ;;
    *) echo "WARN: could not identify the AP interface for $MT6000_AP_SSID" ;;
  esac
  _lan_br=br-private
  [ "$AP_NETWORK" = "lan" ] && _lan_br=br-lan
  if [ -d "/sys/class/net/$_lan_br/brif" ]; then
    echo "$_lan_br members: $(ls "/sys/class/net/$_lan_br/brif" | tr '\n' ' ')"
  fi
fi
/etc/init.d/firewall reload >/dev/null 2>&1
/etc/init.d/unbound restart >/dev/null 2>&1
/etc/init.d/dnsmasq restart >/dev/null 2>&1
/etc/init.d/openmptcprouter restart >/dev/null 2>&1
sleep 20
# openmptcprouter restart does not always bring the proxy back; start it
# explicitly and give the trackers time to install rules.
/etc/init.d/shadowsocks-rust restart >/dev/null 2>&1
/etc/init.d/mqvpn restart >/dev/null 2>&1
if [ -n "$STARGATE_PSK" ]; then
  # The WAN tracker instances are created at service start; without this the
  # new wwan interface has a route and endpoint but is never health-tracked.
  /etc/init.d/omr-tracker restart >/dev/null 2>&1
fi
sleep 15

# The MPTCP endpoints are re-added by the hotplug/tracker after the WAN
# reconfiguration; wait for them so the post-apply check is meaningful.
_i=0
while [ "$_i" -lt 20 ]; do
  ip -4 mptcp endpoint 2>/dev/null | grep -q 'dev phy1-sta0' && break
  _i=$((_i + 1))
  sleep 1
done

# --- 7b. Shadowsocks 2022 authentication -----------------------------------
# The VPS shadowsocks-go server runs SIP022 multi-user: its client password is
# "<serverPSK>:<userPSK>", not the bare server PSK. A stale bare PSK still
# completes the TCP handshake and is then reset by the server, so the tracker
# reports "up" while every tunnelled flow fails (curl: "Recv failure" /
# "(56)"). A healthy SOCKS probe is the only reliable auth check; the OMR
# server API is authoritative, so force a config pull instead of guessing.
_ss_tracker_port="$(uci -q get shadowsocks-rust.tracker_sss0.local_port)"
_ss_tracker_port="${_ss_tracker_port:-1111}"
_ss_probe() {
  _code="$(curl -sS -m 10 --socks5-hostname "127.0.0.1:$_ss_tracker_port" \
    -o /dev/null -w '%{http_code}' http://1.1.1.1/ 2>/dev/null || true)"
  case "$_code" in 2??|3??) return 0 ;; *) return 1 ;; esac
}
_ss_wait() {
  # A WAN that has carrier but no internet can stay "up" for ~90s before the
  # tracker marks it down and drops it from the server's multipath route.
  _n=0
  while [ "$_n" -lt 18 ]; do
    _ss_probe && return 0
    _n=$((_n + 1))
    sleep 5
  done
  return 1
}
if [ "$(uci -q get openmptcprouter.settings.proxy)" = "shadowsocks-rust" ]; then
  # The server API is authoritative for the SIP022 password; pull it once now
  # instead of waiting for the once-a-minute omr-schedule pass.
  for _s in $(uci -q show openmptcprouter 2>/dev/null |
      sed -n 's/^openmptcprouter\.\([A-Za-z0-9_]*\)=server$/\1/p'); do
    uci -q set "openmptcprouter.$_s.get_config=1"
  done
  uci -q commit openmptcprouter
  /etc/init.d/openmptcprouter-vps restart >/dev/null 2>&1 || true
  _i=0
  while [ "$_i" -lt 12 ] && [ "$(uci -q get openmptcprouter.vps.get_config)" = "1" ]; do
    _i=$((_i + 1))
    sleep 5
  done
  /etc/init.d/shadowsocks-rust restart >/dev/null 2>&1 || true
  if _ss_wait; then
    say "proxy auth ok"
  else
    say "WARN: proxy SOCKS probe failed; the egress check below decides"
  fi
fi

# --- 8. verify --------------------------------------------------------------
_verify_fail=0
echo "--- interfaces ---"
ip -br -4 a | grep -E 'eth1|lan[0-9]|wwan|wlan' || true
echo "--- wan2 address ---"
ip -4 addr show lan2 2>/dev/null | sed -n '2p'
echo "--- wwan address ---"
ip -4 -o addr show phy1-sta0 2>/dev/null | awk '{print $2, $4}'
echo "--- table 13 (StarGate WAN) ---"
ip route show table 13 2>/dev/null | head -4
echo "--- sta ssid/radio ---"
echo "$(uci -q get wireless.$STA_SEC.ssid) on $(uci -q get wireless.$STA_SEC.device)"
echo "--- default routes ---"
ip route | grep '^default' || echo none
echo "--- dns ---"
nslookup example.com >/dev/null 2>&1 && echo DNS_OK || echo DNS_FAIL
echo "--- egress (expect the VPS) ---"
# The tunnel takes a few seconds to converge after the proxy restart; retry
# before failing so a transient start does not look like a broken apply.
egress=""
_i=0
while [ "$_i" -lt 12 ]; do
  egress="$(curl -4 -sS -m 10 http://ifconfig.me 2>/dev/null || true)"
  [ -n "$OMR_SERVER" ] && [ "$egress" = "$OMR_SERVER" ] && break
  _i=$((_i + 1))
  sleep 5
done
echo "${egress:-unavailable}"
if [ -n "$OMR_SERVER" ] && [ "$egress" != "$OMR_SERVER" ]; then
  echo "FAIL: egress ${egress:-none} does not match OMR server $OMR_SERVER"
  _verify_fail=1
fi
echo "--- mptcp endpoints ---"
ip -4 mptcp endpoint 2>/dev/null || true
echo "--- firewall wan zone ---"
uci -q get firewall.zone_wan.network
echo "--- dhcp leases ---"
cat /tmp/dhcp.leases 2>/dev/null || true
echo "--- omr trackers ---"
ps w | grep omr-tracker | grep -v grep | awk '{print $NF}' | tr '\n' ' '
echo
if [ "$_verify_fail" = 1 ]; then
  echo "APPLY: fail"
  exit 1
fi
echo "APPLY: ok"
