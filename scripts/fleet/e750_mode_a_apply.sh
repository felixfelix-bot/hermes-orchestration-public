#!/usr/bin/env bash
# e750_mode_a_apply.sh — configure the E750 as a 2.4 GHz STA gateway.
#
#   external AP (2.4 GHz)  <-- STA --  E750  -- LAN 192.0.2.8.1/24 + NAT --> MT6000 lan1
#
# The PSK is read from OpenBao (`secret/fleet/mt6000-sta` by default) and streamed
# to the E750 in a mode-0600 temp file; it is never printed or committed.
#
# Env:
#   E750_HOST                 default 192.0.2.8.1
#   E750_STA_SSID             default hermes-lan (StarGate/fleet via env)
#   E750_STA_SECRET_FIELD     default hermes_lan_psk
#   E750_STA_ENCRYPTION       default psk2
#   E750_STA_CHANNEL          default 11 (same channel as the AP)
#   E750_AP_SSID              default TollGate-E750
#   E750_AP_DISABLED          default 1 (quiesced until a test enables it)
#   E750_LAN_CIDR             default 192.0.2.8.1/24
#   E750_SSH_KEY              optional private key (defaults to TOLLGATE_SSH_KEY)
#   E750_KNOWN_HOSTS          default /tmp/e750-known-hosts
#   E750_STA_SECRET           default secret/fleet/mt6000-sta
#   E750_STA_PSK              explicit PSK (tests only; prefer BAO_TOKEN/BAO_EXEC)
#   BAO_TOKEN                 read OpenBao directly (AppRole/exports)
#   BAO_EXEC                  default ~/hermes-trust-root/scripts/bao-exec.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${E750_HOST:-192.0.2.8.1}"
SSID="${E750_STA_SSID:-hermes-lan}"
ENC="${E750_STA_ENCRYPTION:-psk2}"
FIELD="${E750_STA_SECRET_FIELD:-hermes_lan_psk}"
CIDR="${E750_LAN_CIDR:-192.0.2.8.1/24}"
CHANNEL="${E750_STA_CHANNEL:-11}"
AP_SSID="${E750_AP_SSID:-TollGate-E750}"
AP_DISABLED="${E750_AP_DISABLED:-1}"
SECRET="${E750_STA_SECRET:-secret/fleet/mt6000-sta}"
BAO_EXEC="${BAO_EXEC:-$HOME/hermes-trust-root/scripts/bao-exec.sh}"
BAO_BIN="${BAO_BIN:-$(command -v bao 2>/dev/null || echo "$HOME/.local/bin/bao")}"
KEY="${E750_SSH_KEY:-${TOLLGATE_SSH_KEY:-}}"
KNOWN="${E750_KNOWN_HOSTS:-/tmp/e750-known-hosts}"
JUMP="${E750_JUMP:-}"
MT6000_KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile="$KNOWN")
KEY_ARGS=()
[ -n "$KEY" ] && KEY_ARGS=(-i "$KEY")
PROXY=()
if [ -n "$JUMP" ]; then
  PROXY=(-o "ProxyCommand=ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/tmp/fleet-known-hosts -i $MT6000_KEY -W %h:%p $JUMP")
fi

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
rsh() { ssh "${SSH_OPTS[@]}" "${PROXY[@]}" "${KEY_ARGS[@]}" "root@$HOST" "$@"; }

PSK="${E750_STA_PSK:-}"
if [ -z "$PSK" ]; then
  if [ -n "${BAO_TOKEN:-}" ] && [ -x "$BAO_BIN" ]; then
    say "reading $FIELD from OpenBao ($SECRET) with BAO_TOKEN"
    PSK="$("$BAO_BIN" kv get -field="$FIELD" "$SECRET" 2>/dev/null)"
  elif [ -x "$BAO_EXEC" ]; then
    say "reading $FIELD from OpenBao ($SECRET) via BAO_EXEC"
    PSK="$("$BAO_EXEC" "bao kv get -field=$FIELD $SECRET" 2>/dev/null)"
  else
    die "set E750_STA_PSK, or provide BAO_TOKEN/BAO_EXEC"
  fi
fi
[ -n "$PSK" ] || die "empty $FIELD"

say "checking SSH to $HOST"
rsh 'echo OK' >/dev/null || die "cannot SSH to $HOST"

say "staging the PSK on the E750 (mode 0600)"
printf '%s\n' "$PSK" | rsh 'umask 077; cat > /tmp/e750-sta.key'

say "applying Mode A: $SSID ($ENC) ch$CHANNEL, AP $AP_SSID, LAN $CIDR"
cat <<'EOS' | rsh 'cat > /tmp/e750-apply.sh'
#!/bin/sh
set -e
trap 'rm -f /tmp/e750-sta.key' EXIT INT TERM
key="$(cat /tmp/e750-sta.key)"
[ -n "$key" ] || { echo "empty PSK" >&2; exit 1; }

# U-Boot environment access (survives sysupgrade -n).
printf '/dev/mtd1 0x0 0x10000 0x10000\n' > /etc/fw_env.config

# The 4G QMI WAN has no SIM; keep it disabled.
if uci -q get network.wan >/dev/null; then uci set network.wan.disabled='1'; fi
if uci -q get network.wan6 >/dev/null; then uci set network.wan6.disabled='1'; fi

# 2.4 GHz radio and STA interface
uci set wireless.radio0.channel="$STA_CHANNEL"
uci set wireless.radio0.country="DE"
uci set wireless.radio0.htmode="HT20"
uci set wireless.radio0.disabled="0"
uci set wireless.sta=wifi-iface
uci set wireless.sta.device="radio0"
uci set wireless.sta.mode="sta"
uci set wireless.sta.ssid="$STA_SSID"
uci set wireless.sta.encryption="$STA_ENC"
uci set wireless.sta.key="$key"
uci set wireless.sta.network="wwan"
uci set wireless.sta.disabled="0"

# Test AP on the same radio; disabled until a lease enables it.
uci set wireless.default_radio0.device="radio0"
uci set wireless.default_radio0.network="lan"
uci set wireless.default_radio0.mode="ap"
uci set wireless.default_radio0.ssid="$AP_SSID"
uci set wireless.default_radio0.encryption="none"
uci set wireless.default_radio0.disabled="$AP_DISABLED"

# upstream DHCP
uci set network.wwan=interface
uci set network.wwan.proto="dhcp"
uci -q delete network.wwan.device

# LAN + DHCP
uci set network.lan.ipaddr="$LAN_CIDR"
uci set network.lan.netmask="255.255.255.0"
uci set dhcp.lan.interface="lan"
uci set dhcp.lan.start="100"
uci set dhcp.lan.limit="150"
uci set dhcp.lan.leasetime="12h"
uci set dhcp.lan.ignore="0"

# Add wwan to the existing WAN zone (anonymous or named) and keep NAT.
zone="$(uci show firewall | sed -n "s/^\(firewall\.[^.]*\)\.name='wan'$/\1/p" | head -1)"
[ -n "$zone" ] || { echo "WAN firewall zone not found" >&2; exit 1; }
if ! uci -q get "$zone.network" | tr ' ' '\n' | grep -qx wwan; then
  uci add_list "$zone.network='wwan'"
fi
uci set "$zone.masq='1'"
uci set "$zone.mtu_fix='1'"

uci commit wireless
uci commit network
uci commit dhcp
uci commit firewall
echo CONFIG_COMMITTED

# Detached from the SSH session, so a brief LAN/WiFi reset cannot abort us.
wifi reload >/dev/null 2>&1 || wifi up >/dev/null 2>&1 || true
ifup wwan >/dev/null 2>&1 || true
/etc/init.d/dnsmasq restart >/dev/null 2>&1 || true
sleep 15
echo RELOAD_DONE
EOS

say "starting the config/reload in the background"
rsh "STA_SSID='$SSID' STA_ENC='$ENC' LAN_CIDR='$CIDR' STA_CHANNEL='$CHANNEL' AP_SSID='$AP_SSID' AP_DISABLED='$AP_DISABLED' sh -c 'if command -v setsid >/dev/null 2>&1; then setsid sh /tmp/e750-apply.sh >/tmp/e750-apply.log 2>&1 </dev/null & elif command -v nohup >/dev/null 2>&1; then nohup sh /tmp/e750-apply.sh >/tmp/e750-apply.log 2>&1 </dev/null & else sh /tmp/e750-apply.sh >/tmp/e750-apply.log 2>&1 </dev/null & fi; echo STARTED'" || true

sleep 30
say "verifying"
for attempt in 1 2 3 4; do
  if rsh 'cat /tmp/e750-apply.log 2>/dev/null; echo "--state--"; set +e
      echo "sta: $(uci -q get wireless.sta.ssid) / $(uci -q get wireless.sta.encryption)"
      echo "ap:  $(uci -q get wireless.default_radio0.ssid) disabled=$(uci -q get wireless.default_radio0.disabled)"
      echo "lan: $(uci -q get network.lan.ipaddr)"
      echo "bootcmd: $(fw_printenv bootcmd 2>/dev/null)"
      iw dev 2>/dev/null | grep -E "Interface|ssid|type|channel" || true
      echo "--link--"; iw dev phy1-sta0 link 2>/dev/null | head -4
      echo "--ifstatus--"; ifstatus wwan 2>/dev/null | grep -E "\"up\"|\"l3_device\"|\"address\"|\"gateway\"" | head -6
      echo "--addr--"; ip -4 -o addr show 2>/dev/null | grep -E "phy1-sta0|br-lan" || true
      echo "--ping--"; ping -c1 -W2 1.1.1.1 2>&1 | tail -2
      echo "--egress--"; wget -qO- --timeout=8 http://ifconfig.me 2>/dev/null | head -1; echo' 2>&1; then
    break
  fi
  say "verification attempt $attempt failed; retrying"
  sleep 10
done

say "done — if the LAN CIDR changed, reboot/reconnect at the new address"
