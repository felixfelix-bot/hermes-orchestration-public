#!/usr/bin/env bash
# mt6000_omr_client_apply.sh — apply the Hermes OMR client config to the MT6000.
#
# Runs on the controller (T14). Ships the remote script plus secrets to the
# serial host (node-f) and executes it on the router console through the shared
# serial mutex. Secrets are passed as base64-decoded environment variables and
# are never printed or committed.
#
# Usage:
#   STARGATE_PSK_FILE=~/.secrets/stargate.psk make mt6000-omr-client-apply
#   STARGATE_PSK='...' OMR_SERVER_KEY='...' ./scripts/fleet/mt6000_omr_client_apply.sh
#
# Env:
#   MT6000_SERIAL_HOST   default node-f
#   MT6000_SERIAL_DEV    default /dev/ttyUSB0
#   MT6000_SERIAL_LOCK   default /run/lock/hermes-mt6000-serial.lock
#   OMR_SERVER           default 167.235.218.44
#   OMR_SERVER_KEY       or OMR_SERVER_KEY_FILE  (optional; pulls tunnel keys)
#   STARGATE_SSID        default StarGate
#   STARGATE_RADIO       default radio1 (use radio0 for 2.4 GHz)
#   STARGATE_PSK         or STARGATE_PSK_FILE    (empty => skip the WiFi STA)
#   MT6000_NR7101_WAN_ENABLED  1 => enable the NR7101 WAN from host_vars
#   MT6000_NR7101_WAN_REMOVE   1 => remove the NR7101 WAN
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MT6000_SERIAL_HOST:-node-f}"
DEV="${MT6000_SERIAL_DEV:-/dev/ttyUSB0}"
LOCK="${MT6000_SERIAL_LOCK:-/run/lock/hermes-mt6000-serial.lock}"
OMR_SERVER="${OMR_SERVER:-167.235.218.44}"
STARGATE_SSID="${STARGATE_SSID:-StarGate}"
STARGATE_RADIO="${STARGATE_RADIO:-radio1}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile=/tmp/fleet-known-hosts)

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
say() { printf '==> %s\n' "$*"; }

# Resolve secrets without echoing them.
read_secret() { # <var-name> <file-var-name>
  local direct="${!1:-}" file_var="$2" file_path="${!2:-}"
  if [ -n "$direct" ]; then printf '%s' "$direct"; return 0; fi
  if [ -n "$file_path" ]; then
    [ -r "$file_path" ] || die "cannot read $file_var=$file_path"
    tr -d '\n' <"$file_path"
    return 0
  fi
  printf ''
}

OMR_KEY="$(read_secret OMR_SERVER_KEY OMR_SERVER_KEY_FILE)"
STARGATE_KEY="$(read_secret STARGATE_PSK STARGATE_PSK_FILE)"
AP_KEY="$(read_secret MT6000_AP_PSK MT6000_AP_PSK_FILE)"

say "serial host $HOST ($DEV), OMR server $OMR_SERVER"
say "OMR server key: $([ -n "$OMR_KEY" ] && echo provided || echo 'not provided (leave existing)')"
say "StarGate PSK:   $([ -n "$STARGATE_KEY" ] && echo provided || echo 'not provided (skip STA)')"
say "hermes-lan PSK: $([ -n "$AP_KEY" ] && echo provided || echo 'not provided (skip AP)')"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
umask 077

# Address pinning comes from host_vars (single source of truth), not from
# hardcoded values in this script.
read FIELD_RESERVATIONS FIELD_DNS_DOMAIN <<EOF
$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
rows = doc.get("mt6000_dhcp_reservations") or []
print(";".join(f"{r['name']}|{r['mac']}|{r['ip']}" for r in rows))
print(doc.get("mt6000_dns_domain", "lan"))
PY
)
EOF
RESERVATIONS="$FIELD_RESERVATIONS"
DNS_DOMAIN="$FIELD_DNS_DOMAIN"
AP_SSID="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_ap_ssid",""))' "$ROOT/host_vars/mt6000.yml")"
AP_RADIO="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_ap_radio","radio0"))' "$ROOT/host_vars/mt6000.yml")"
AP_ENC="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_ap_encryption","sae-mixed"))' "$ROOT/host_vars/mt6000.yml")"
AP_NETWORK="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_ap_network","private"))' "$ROOT/host_vars/mt6000.yml")"
AP_ISOLATE="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_ap_isolate",0))' "$ROOT/host_vars/mt6000.yml")"
WAN4_MULTIPATH="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_wan4_multipath","backup"))' "$ROOT/host_vars/mt6000.yml")"

# Optional NR7101 cellular WAN. host_vars is the source of truth; the two
# enable/remove env vars are deliberate overrides for a one-shot deploy.
NR7101_WAN="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
n = doc.get("mt6000_nr7101_wan") or {}
print("|".join([
    "1" if n.get("enabled") else "0",
    n.get("device", "lan3"),
    n.get("interface", "wan3"),
    n.get("proto", "static"),
    n.get("ipaddr", "192.0.2.1.251"),
    n.get("netmask", "255.255.255.0"),
    n.get("gateway", "192.0.2.1.1"),
    n.get("defaultroute", 0),
    str(n.get("table", 11)),
    str(n.get("metric", 11)),
    n.get("multipath", "on"),
]))
PY
)"
IFS='|' read -r NR_ENABLED NR_DEVICE NR_IFACE NR_PROTO NR_IPADDR NR_NETMASK NR_GATEWAY NR_DEFAULTROUTE NR_TABLE NR_METRIC NR_MULTIPATH <<EOF
$NR7101_WAN
EOF
NR_ENABLED="${MT6000_NR7101_WAN_ENABLED:-$NR_ENABLED}"
NR_REMOVE="${MT6000_NR7101_WAN_REMOVE:-0}"
say "NR7101 WAN: enabled=$NR_ENABLED remove=$NR_REMOVE iface=$NR_IFACE dev=$NR_DEVICE"
say "DHCP reservations: $(printf '%s' "$RESERVATIONS" | tr ';' '\n' | grep -c .) entries, domain ${DNS_DOMAIN:-lan}"

# Ship the serial runner and the remote script to the serial host.
scp -q "${SSH_OPTS[@]}" "$ROOT/scripts/fleet/mt6000_serial_run.py" "$HOST:/tmp/mt6000_serial_run.py"
scp -q "${SSH_OPTS[@]}" "$ROOT/scripts/fleet/mt6000_omr_client_apply.remote.sh" "$HOST:/tmp/mt6000_remote.sh"

# Build the console payload. Secrets are base64 so they survive the UART
# safely and never appear as plaintext.
{
  if [ -n "$OMR_KEY" ]; then
    printf "export OMR_SERVER_KEY=\$(echo '%s' | base64 -d)\n" \
      "$(printf '%s' "$OMR_KEY" | base64 -w0)"
  fi
  if [ -n "$STARGATE_KEY" ]; then
    printf "export STARGATE_PSK=\$(echo '%s' | base64 -d)\n" \
      "$(printf '%s' "$STARGATE_KEY" | base64 -w0)"
  fi
  if [ -n "$AP_KEY" ]; then
    printf "export MT6000_AP_PSK=\$(echo '%s' | base64 -d)\n" \
      "$(printf '%s' "$AP_KEY" | base64 -w0)"
  fi
  printf 'export MT6000_AP_SSID=%q\n' "$AP_SSID"
  printf 'export MT6000_AP_RADIO=%q\n' "$AP_RADIO"
  printf 'export MT6000_AP_ENCRYPTION=%q\n' "$AP_ENC"
  printf 'export MT6000_AP_NETWORK=%q\n' "$AP_NETWORK"
  printf 'export MT6000_AP_ISOLATE=%q\n' "$AP_ISOLATE"
  printf 'export MT6000_WAN4_MULTIPATH=%q\n' "$WAN4_MULTIPATH"
  printf 'export MT6000_NR7101_WAN_ENABLED=%q\n' "$NR_ENABLED"
  printf 'export MT6000_NR7101_WAN_REMOVE=%q\n' "$NR_REMOVE"
  printf 'export MT6000_NR7101_INTERFACE=%q\n' "$NR_IFACE"
  printf 'export MT6000_NR7101_DEVICE=%q\n' "$NR_DEVICE"
  printf 'export MT6000_NR7101_PROTO=%q\n' "$NR_PROTO"
  printf 'export MT6000_NR7101_IPADDR=%q\n' "$NR_IPADDR"
  printf 'export MT6000_NR7101_NETMASK=%q\n' "$NR_NETMASK"
  printf 'export MT6000_NR7101_GATEWAY=%q\n' "$NR_GATEWAY"
  printf 'export MT6000_NR7101_DEFAULTROUTE=%q\n' "$NR_DEFAULTROUTE"
  printf 'export MT6000_NR7101_TABLE=%q\n' "$NR_TABLE"
  printf 'export MT6000_NR7101_METRIC=%q\n' "$NR_METRIC"
  printf 'export MT6000_NR7101_MULTIPATH=%q\n' "$NR_MULTIPATH"
  printf 'export MT6000_RESERVATIONS=%q\n' "$RESERVATIONS"
  printf 'export MT6000_DNS_DOMAIN=%q\n' "$DNS_DOMAIN"
  printf 'export OMR_SERVER=%q\n' "$OMR_SERVER"
  printf 'export STARGATE_SSID=%q\n' "$STARGATE_SSID"
  printf 'export STARGATE_RADIO=%q\n' "$STARGATE_RADIO"
  cat "$ROOT/scripts/fleet/mt6000_omr_client_apply.remote.sh"
} >"$TMP/payload.sh"

scp -q "${SSH_OPTS[@]}" "$TMP/payload.sh" "$HOST:/tmp/mt6000_apply_payload.sh"

say "applying over the serial console (mutex $LOCK)"
ssh "${SSH_OPTS[@]}" "$HOST" \
  "chmod 700 /tmp/mt6000_serial_run.py /tmp/mt6000_apply_payload.sh; \
   MT6000_SERIAL_DEV='$DEV' MT6000_SERIAL_LOCK='$LOCK' MT6000_SERIAL_TIMEOUT=480 \
   /tmp/mt6000_serial_run.py /tmp/mt6000_apply_payload.sh; \
   rc=\$?; rm -f /tmp/mt6000_apply_payload.sh /tmp/mt6000_remote.sh; exit \$rc"
