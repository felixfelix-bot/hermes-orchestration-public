#!/usr/bin/env bash
# mt6000_ap_client_apply.sh — move a fleet node onto the MT6000 `hermes-lan` AP.
#
# Supports netplan/networkd nodes (node-e, node-f) and NetworkManager nodes
# (node-b, node-a, T14). The PSK is streamed over SSH stdin; it never appears in
# argv, shell history, or a tracked file.
#
# Usage:
#   MT6000_AP_PSK_FILE=~/.secrets/mt6000-ap.psk \
#     ./scripts/fleet/mt6000_ap_client_apply.sh --host node-e
#   ./scripts/fleet/mt6000_ap_client_apply.sh --host node-e --revert
#
# Safety: a detached 180 s rollback timer restores the previous profile unless
# the node obtains a 192.0.2.50.x address first.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST=""
REVERT=0
SSID="${MT6000_AP_SSID:-hermes-lan}"

while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST="${2:-}"; shift 2 ;;
    --revert) REVERT=1; shift ;;
    --ssid) SSID="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 64 ;;
  esac
done
[ -n "$HOST" ] || { echo "usage: $0 --host <node> [--revert]" >&2; exit 64; }

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile=/tmp/fleet-known-hosts)

PSK=""
if [ "$REVERT" = 0 ]; then
  if [ -n "${MT6000_AP_PSK:-}" ]; then
    PSK="$MT6000_AP_PSK"
  elif [ -n "${MT6000_AP_PSK_FILE:-}" ]; then
    PSK="$(tr -d '\n' <"$MT6000_AP_PSK_FILE")"
  else
    echo "ERROR: set MT6000_AP_PSK or MT6000_AP_PSK_FILE" >&2
    exit 64
  fi
  [ -n "$PSK" ] || { echo "ERROR: empty PSK" >&2; exit 64; }
fi

TS="$(date -u +%Y%m%dT%H%M%SZ)"

# Remote runner (no secrets in this file).
RUNNER="$(mktemp)"
trap 'rm -f "$RUNNER"' EXIT
cat >"$RUNNER" <<'RUN'
#!/bin/sh
set -u
MODE="$1"; SSID="$2"; TS="$3"
BK=/root/hermes-ap-backup
mkdir -p "$BK"
RESULT="$BK/result"
rm -f "$RESULT"

restore_netplan() {
  if [ -f "$BK/00-installer-config.yaml.$TS" ]; then
    cp "$BK/00-installer-config.yaml.$TS" /etc/netplan/00-installer-config.yaml
  fi
  rm -f /etc/netplan/60-hermes-lan.yaml
  netplan apply >/dev/null 2>&1 || true
}

case "$MODE" in
  reverts)
    # netplan revert
    if [ -f "$BK/00-installer-config.yaml.$TS" ]; then
      restore_netplan
      echo "reverted netplan from $TS" >"$RESULT"
    else
      LATEST="$(ls -1t "$BK"/00-installer-config.yaml.* 2>/dev/null | head -1)"
      if [ -n "$LATEST" ]; then
        cp "$LATEST" /etc/netplan/00-installer-config.yaml
        rm -f /etc/netplan/60-hermes-lan.yaml
        netplan apply >/dev/null 2>&1 || true
        echo "reverted netplan from $LATEST" >"$RESULT"
      else
        echo "no netplan backup to restore" >"$RESULT"
        exit 1
      fi
    fi
    ;;
  revertn)
    nmcli connection delete hermes-lan >/dev/null 2>&1 || true
    echo "deleted NetworkManager profile hermes-lan" >"$RESULT"
    ;;
  nets)
    cp /etc/netplan/00-installer-config.yaml "$BK/00-installer-config.yaml.$TS"
    rm -f /etc/netplan/00-installer-config.yaml
    # Detached rollback unless cancelled after a successful lease.
    nohup sh -c "sleep 180; cp $BK/00-installer-config.yaml.$TS /etc/netplan/00-installer-config.yaml; rm -f /etc/netplan/60-hermes-lan.yaml; netplan apply" >/dev/null 2>&1 &
    echo $! >"$BK/rollback.pid"
    netplan apply >/dev/null 2>&1
    i=0
    while [ $i -lt 60 ]; do
      if ip -4 -o addr show 2>/dev/null | grep -q '192\.168\.50\.'; then
        kill "$(cat "$BK/rollback.pid")" 2>/dev/null || true
        rm -f "$BK/rollback.pid"
        echo "ok: $(ip -4 -o addr show | awk '/192\.168\.50\./{print $2" "$4}' | head -1)" >"$RESULT"
        break
      fi
      sleep 2
      i=$((i + 2))
    done
    if [ ! -s "$RESULT" ] || ! grep -q '^ok:' "$RESULT" 2>/dev/null; then
      restore_netplan
      echo "fail: no 192.0.2.50.x lease; restored $TS" >"$RESULT"
      exit 1
    fi
    ;;
  nms)
    nmcli connection delete hermes-lan >/dev/null 2>&1 || true
    nmcli connection reload >/dev/null 2>&1 || true
    nmcli connection up hermes-lan >/dev/null 2>&1 || nmcli connection up id hermes-lan >/dev/null 2>&1 || true
    i=0
    while [ $i -lt 60 ]; do
      if ip -4 -o addr show 2>/dev/null | grep -q '192\.168\.50\.'; then
        echo "ok: $(ip -4 -o addr show | awk '/192\.168\.50\./{print $2" "$4}' | head -1)" >"$RESULT"
        break
      fi
      sleep 2
      i=$((i + 2))
    done
    if ! grep -q '^ok:' "$RESULT" 2>/dev/null; then
      nmcli connection delete hermes-lan >/dev/null 2>&1 || true
      echo "fail: no 192.0.2.50.x lease; removed profile" >"$RESULT"
      exit 1
    fi
    ;;
esac
RUN

scp -q "${SSH_OPTS[@]}" "$RUNNER" "$HOST:/tmp/hermes-ap-run.sh"

# Detect the node's network manager.
MANAGER="$(ssh "${SSH_OPTS[@]}" "$HOST" 'systemctl is-active NetworkManager 2>/dev/null || true')"
WIFI_IFACE="$(ssh "${SSH_OPTS[@]}" "$HOST" 'for d in /sys/class/net/wl*; do [ -e "$d" ] && { echo "${d##*/}"; break; }; done')"
[ -n "$WIFI_IFACE" ] || { echo "ERROR: no wireless interface on $HOST" >&2; exit 1; }
echo "==> $HOST: manager=${MANAGER:-unknown} iface=$WIFI_IFACE ssid=$SSID revert=$REVERT"

if [ "$REVERT" = 1 ]; then
  if [ "$MANAGER" = "active" ]; then
    ssh "${SSH_OPTS[@]}" "$HOST" "sudo -n sh /tmp/hermes-ap-run.sh revertn '$SSID' '$TS'; cat /root/hermes-ap-backup/result 2>/dev/null"
  else
    ssh "${SSH_OPTS[@]}" "$HOST" "sudo -n sh /tmp/hermes-ap-run.sh reverts '$SSID' '$TS'; cat /root/hermes-ap-backup/result 2>/dev/null"
  fi
  exit 0
fi

if [ "$MANAGER" = "active" ]; then
  # NetworkManager keyfile, streamed over stdin (PSK never in argv).
  NM_TMP="$(mktemp)"
  cat >"$NM_TMP" <<EOF
[connection]
id=hermes-lan
type=wifi
autoconnect=true
autoconnect-priority=100

[wifi]
mode=infrastructure
ssid=$SSID

[wifi-security]
key-mgmt=wpa-psk
psk=$PSK

[ipv4]
method=auto

[ipv6]
method=ignore
EOF
  ssh "${SSH_OPTS[@]}" "$HOST" 'sudo -n tee /etc/NetworkManager/system-connections/hermes-lan.nmconnection >/dev/null && sudo -n chmod 600 /etc/NetworkManager/system-connections/hermes-lan.nmconnection' <"$NM_TMP"
  rm -f "$NM_TMP"
  ssh "${SSH_OPTS[@]}" "$HOST" "sudo -n nohup sh /tmp/hermes-ap-run.sh nms '$SSID' '$TS' >/dev/null 2>&1 & echo started"
else
  # netplan file, streamed over stdin.
  NP_TMP="$(mktemp)"
  cat >"$NP_TMP" <<EOF
network:
  version: 2
  renderer: networkd
  wifis:
    $WIFI_IFACE:
      dhcp4: true
      dhcp4-overrides:
        use-routes: true
      access-points:
        $SSID:
          auth:
            key-management: psk
            password: "$PSK"
EOF
  ssh "${SSH_OPTS[@]}" "$HOST" 'sudo -n tee /etc/netplan/60-hermes-lan.yaml >/dev/null && sudo -n chmod 600 /etc/netplan/60-hermes-lan.yaml' <"$NP_TMP"
  rm -f "$NP_TMP"
  ssh "${SSH_OPTS[@]}" "$HOST" "sudo -n nohup sh /tmp/hermes-ap-run.sh nets '$SSID' '$TS' >/dev/null 2>&1 & echo started"
fi

echo "==> switch started; the node will reconnect on $SSID (rollback after 180s if no lease)"
