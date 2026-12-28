#!/usr/bin/env bash
# mt6000_canary_gate.sh — decide whether it is safe to move the main switch.
#
# Asks the router (over the serial console) to verify, for every expected
# canary in host_vars/mt6000.yml:
#   * a DHCP lease for the reserved address exists,
#   * the node answers on the OMR LAN,
#   * <name>.lan resolves.
#
# Exits non-zero unless at least MT6000_MIN_CANARIES nodes pass. This is the
# gate in docs/MT6000-OMR-CUTOVER.md before the whole-fleet move.
#
# Env:
#   MT6000_MIN_CANARIES  required total (default 3)
#   MT6000_SERIAL_HOST   default node-f
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MT6000_SERIAL_HOST:-node-f}"
SSH_JUMP="${MT6000_SSH_JUMP:-}"
ROUTER="${MT6000_HOST:-192.0.2.50.1}"
ROUTER_KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"
[ -f "$ROUTER_KEY" ] || ROUTER_KEY="$HOME/.ssh/id_ed25519"
DEV="${MT6000_SERIAL_DEV:-/dev/ttyUSB0}"
LOCK="${MT6000_SERIAL_LOCK:-/run/lock/hermes-mt6000-serial.lock}"
MIN="${MT6000_MIN_CANARIES:-3}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile=/tmp/fleet-known-hosts)

# Expected canaries come from the same source as the reservations.
CANARIES="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
rows = doc.get("mt6000_dhcp_reservations") or []
print(";".join(f"{r['name']}|{r['ip']}" for r in rows))
PY
)"

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
{
  printf "export CANARIES=%q\n" "$CANARIES"
  cat <<'SH'
echo "$CANARIES" | tr ';' '\n' | while IFS='|' read -r name ip; do
  [ -n "$name" ] || continue
  if grep -q " $ip " /tmp/dhcp.leases 2>/dev/null; then
    lease=PASS
  else
    lease=FAIL
  fi
  if ping -c1 -W2 "$ip" >/dev/null 2>&1; then
    reach=PASS
  else
    reach=FAIL
  fi
  if nslookup "$name.lan" 192.0.2.50.1 >/dev/null 2>&1; then
    dns=PASS
  else
    dns=FAIL
  fi
  if [ "$lease" = PASS ] && [ "$reach" = PASS ] && [ "$dns" = PASS ]; then
    verdict=UP
  else
    verdict=DOWN
  fi
  echo "CANARY|$name|$ip|lease=$lease|reach=$reach|dns=$dns|$verdict"
done
SH
} >"$TMP"

if [ -n "$SSH_JUMP" ]; then
  ssh "${SSH_OPTS[@]}" -J "$SSH_JUMP" -i "$ROUTER_KEY" "root@$ROUTER" \
    'cat > /tmp/mt6000_canary_gate_payload.sh' <"$TMP"
  OUT="$(ssh "${SSH_OPTS[@]}" -J "$SSH_JUMP" -i "$ROUTER_KEY" "root@$ROUTER" \
    'sh /tmp/mt6000_canary_gate_payload.sh; rc=$?; rm -f /tmp/mt6000_canary_gate_payload.sh; exit $rc')"
else
  scp -q "${SSH_OPTS[@]}" "$ROOT/scripts/fleet/mt6000_serial_run.py" "$HOST:/tmp/mt6000_serial_run.py"
  scp -q "${SSH_OPTS[@]}" "$TMP" "$HOST:/tmp/mt6000_canary_gate_payload.sh"

  OUT="$(ssh "${SSH_OPTS[@]}" "$HOST" \
    "chmod 700 /tmp/mt6000_serial_run.py /tmp/mt6000_canary_gate_payload.sh; \
     MT6000_SERIAL_DEV='$DEV' MT6000_SERIAL_LOCK='$LOCK' MT6000_SERIAL_TIMEOUT=180 \
     /tmp/mt6000_serial_run.py /tmp/mt6000_canary_gate_payload.sh; \
     rc=\$?; rm -f /tmp/mt6000_canary_gate_payload.sh; exit \$rc")"
fi

printf '%s\n' "$OUT" | grep '^CANARY|' | awk -F'|' '{
  printf "%-10s %-15s %-10s %-10s %-8s %s\n", $2, $3, $4, $5, $6, $7
}'

UP="$(printf '%s\n' "$OUT" | grep -c '|UP$' || true)"
echo
echo "canaries up: ${UP}/${MIN} required"
if [ "$UP" -lt "$MIN" ]; then
  echo "GATE: BLOCKED — connect the remaining canaries to the small switch on eth1"
  exit 1
fi
echo "GATE: READY — all checks pass; rehearse rollback before moving the main switch"
