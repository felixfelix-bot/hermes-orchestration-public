#!/usr/bin/env bash
# mt6000_omr_verify.sh — run the OMR client verification on the live MT6000.
#
# Ships the serial runner and a payload (verification script + expected egress)
# to the serial host (node-f) and executes it over the UART. The exit code is the
# router-side exit code, so this works directly in CI or as a gate before moving
# the main switch.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MT6000_SERIAL_HOST:-node-f}"
# Optional direct path: when the serial host is out of reach, run the same
# payload over SSH through a jump host, e.g.
#   MT6000_SSH_JUMP=fleet@192.0.2.2.121 make mt6000-omr-verify
SSH_JUMP="${MT6000_SSH_JUMP:-}"
ROUTER="${MT6000_HOST:-192.0.2.50.1}"
ROUTER_KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"
[ -f "$ROUTER_KEY" ] || ROUTER_KEY="$HOME/.ssh/id_ed25519"
DEV="${MT6000_SERIAL_DEV:-/dev/ttyUSB0}"
LOCK="${MT6000_SERIAL_LOCK:-/run/lock/hermes-mt6000-serial.lock}"
EXPECTED_EGRESS="${OMR_SERVER:-167.235.218.44}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile=/tmp/fleet-known-hosts)

RESERVATIONS="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
rows = doc.get("mt6000_dhcp_reservations") or []
print(";".join(f"{r['name']}|{r['mac']}|{r['ip']}" for r in rows))
PY
)"
AP_SSID="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_ap_ssid",""))' "$ROOT/host_vars/mt6000.yml")"
# Encode the repo's sta24 intent (host var) as the router-side assertion value.
STA24_DISABLED="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
sta24 = doc.get("mt6000_sta24_upstream") or {}
print("0" if sta24.get("enabled") else "1")
PY
)"
NR7101_CFG="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
nr = doc.get("mt6000_nr7101_wan") or {}
print("|".join([
    "1" if nr.get("enabled") else "0",
    nr.get("interface", "wan3"),
    nr.get("device", "lan3"),
    nr.get("proto", "dhcp"),
    str(nr.get("table", 11)),
    nr.get("ipaddr", "192.0.2.1.251"),
    nr.get("gateway", "192.0.2.1.1"),
]))
PY
)"
IFS='|' read -r NR7101_ENABLED NR7101_IFACE NR7101_DEVICE NR7101_PROTO NR7101_TABLE NR7101_IPADDR NR7101_GATEWAY <<EOF
$NR7101_CFG
EOF
WAN4_MULTIPATH="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_wan4_multipath","backup"))' "$ROOT/host_vars/mt6000.yml")"

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
{
  printf "export EXPECTED_EGRESS=%q\n" "$EXPECTED_EGRESS"
  printf "export EXPECTED_RESERVATIONS=%q\n" "$RESERVATIONS"
  printf "export EXPECTED_AP_SSID=%q\n" "$AP_SSID"
  printf "export EXPECTED_STA24_DISABLED=%q\n" "$STA24_DISABLED"
  printf "export EXPECTED_WAN4_MULTIPATH=%q\n" "$WAN4_MULTIPATH"
  printf "export EXPECTED_NR7101_WAN=%q\n" "$NR7101_ENABLED"
  printf "export EXPECTED_NR7101_IFACE=%q\n" "$NR7101_IFACE"
  printf "export EXPECTED_NR7101_DEVICE=%q\n" "$NR7101_DEVICE"
  printf "export EXPECTED_NR7101_PROTO=%q\n" "$NR7101_PROTO"
  printf "export EXPECTED_NR7101_TABLE=%q\n" "$NR7101_TABLE"
  printf "export EXPECTED_NR7101_IPADDR=%q\n" "$NR7101_IPADDR"
  printf "export EXPECTED_NR7101_GATEWAY=%q\n" "$NR7101_GATEWAY"
  cat "$ROOT/scripts/fleet/mt6000_omr_verify.remote.sh"
} >"$TMP"

if [ -n "$SSH_JUMP" ]; then
  # dropbear has no sftp-server, so stream the payload and run it in place.
  ssh "${SSH_OPTS[@]}" -J "$SSH_JUMP" -i "$ROUTER_KEY" "root@$ROUTER" \
    'cat > /tmp/mt6000_verify_payload.sh' <"$TMP"
  ssh "${SSH_OPTS[@]}" -J "$SSH_JUMP" -i "$ROUTER_KEY" "root@$ROUTER" \
    'sh /tmp/mt6000_verify_payload.sh; rc=$?; rm -f /tmp/mt6000_verify_payload.sh; exit $rc'
  exit $?
fi

scp -q "${SSH_OPTS[@]}" "$ROOT/scripts/fleet/mt6000_serial_run.py" "$HOST:/tmp/mt6000_serial_run.py"
scp -q "${SSH_OPTS[@]}" "$TMP" "$HOST:/tmp/mt6000_verify_payload.sh"

ssh "${SSH_OPTS[@]}" "$HOST" \
  "chmod 700 /tmp/mt6000_serial_run.py /tmp/mt6000_verify_payload.sh; \
   MT6000_SERIAL_DEV='$DEV' MT6000_SERIAL_LOCK='$LOCK' MT6000_SERIAL_TIMEOUT=180 \
   /tmp/mt6000_serial_run.py /tmp/mt6000_verify_payload.sh; \
   rc=\$?; rm -f /tmp/mt6000_verify_payload.sh; exit \$rc"
