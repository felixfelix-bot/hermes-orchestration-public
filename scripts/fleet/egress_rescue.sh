#!/usr/bin/env bash
# egress_rescue.sh — operator wrapper for the fleet egress fallback (role 85).
#
# Run this from the orchestration repo after connecting the controller to the
# dead gateway's LAN.  It keeps the PSK out of argv/history by reading
# FLEET_WIFI_FALLBACK_PSK from the environment (or prompting privately), and it
# always drives Ansible through a LAN inventory override so `<node>.fips`
# resolution is not required while the mesh is down.
#
# Commands:
#   discover   find the fleet on the current LAN -> /tmp/fleet-lan.ini
#   check      ansible --check --diff for the selected hosts
#   canary     check + apply on one host (default node-f)
#   apply      check + apply on the [wifi_fallback] group
#   verify     status-only run (main inventory by default, after cutover)
#   rollback   stop/disable the watchdog and restore the primary
#   profiles   create ~/.config/hermes/egress-fallback-profiles.json (0600)
#   all        discover + canary + apply (stops before verification)
#
# Options:
#   --host HOST        canary host (default node-f)
#   --limit LIMIT      Ansible limit (default wifi_fallback)
#   --activate MODE    never|deferred|now (default deferred)
#   --key-mgmt MODE    psk|sae (default psk)
#   FLEET_WIFI_FALLBACK_PROFILES  JSON list of {ssid,key_mgmt,psk}
#   --lan-inv PATH     LAN inventory path (default /tmp/fleet-lan.ini)
#   --known-hosts PATH rescue SSH known_hosts (default /tmp/fleet-known-hosts)
#   --inventory main|lan  verify/rollback inventory (default main for verify)
#   --no-check         skip the pre-apply --check
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PLAYBOOK="playbook-fleet-egress-fallback.yml"
LAN_INV="${LAN_INV:-/tmp/fleet-lan.ini}"
PROFILES_FILE="${FLEET_WIFI_FALLBACK_PROFILES_FILE:-$HOME/.config/hermes/egress-fallback-profiles.json}"
KNOWN_HOSTS="${KNOWN_HOSTS:-/tmp/fleet-known-hosts}"
HOST="${HOST:-node-f}"
LIMIT="${LIMIT:-wifi_fallback}"
ACTIVATE="${ACTIVATE:-deferred}"
KEY_MGMT="${KEY_MGMT:-psk}"
INVENTORY="${INV:-main}"
DO_CHECK=1
CMD="${1:-help}"
shift || true

usage() {
  sed -n '2,25p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() { echo "egress-rescue: ERROR: $*" >&2; exit 1; }
info() { echo "egress-rescue: $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --limit) LIMIT="$2"; shift 2 ;;
    --activate) ACTIVATE="$2"; shift 2 ;;
    --key-mgmt) KEY_MGMT="$2"; shift 2 ;;
    --lan-inv) LAN_INV="$2"; shift 2 ;;
    --known-hosts) KNOWN_HOSTS="$2"; shift 2 ;;
    --inventory) INVENTORY="$2"; shift 2 ;;
    --no-check) DO_CHECK=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

export ANSIBLE_CACHE_PLUGIN_CONNECTION="${ANSIBLE_CACHE_PLUGIN_CONNECTION:-/tmp/ansible-factcache}"
mkdir -p "$ANSIBLE_CACHE_PLUGIN_CONNECTION" 2>/dev/null || true
mkdir -p "$(dirname "$KNOWN_HOSTS")" 2>/dev/null || true
touch "$KNOWN_HOSTS"
chmod 600 "$KNOWN_HOSTS"

need_lan() {
  [ -s "$LAN_INV" ] || die "LAN inventory missing/empty: $LAN_INV — run 'make egress-discover' first"
}

found_hosts() {
  awk '/^\[hermes\]/{in_group=1;next} /^\[/{in_group=0}
       in_group && NF && $1 !~ /^#/ {printf "%s%s", sep, $1; sep=","}' "$LAN_INV"
}

normalize_limit() {
  local limit="$1" hosts
  if [ "$limit" = "wifi_fallback" ]; then
    hosts="$(found_hosts)"
    [ -n "$hosts" ] || die "no LAN-reachable Hermes hosts in $LAN_INV"
    printf '%s\n' "$hosts"
  else
    printf '%s\n' "$limit"
  fi
}

require_lan_host() {
  local host="$1"
  found_hosts | tr ',' '\n' | grep -qx "$host" \
    || die "$host is not in $LAN_INV — run 'make egress-discover' or pass HOST=<found node>"
}

drop_host_from_limit() {
  local host="$1" limit="$2"
  printf '%s\n' "$limit" | tr ',' '\n' | grep -vx "$host" | paste -sd, - || true
}

need_profiles() {
  if [ -z "${FLEET_WIFI_FALLBACK_PROFILES:-}" ] && [ -f "$PROFILES_FILE" ]; then
    FLEET_WIFI_FALLBACK_PROFILES="$(cat "$PROFILES_FILE")"
  fi
  if [ -z "${FLEET_WIFI_FALLBACK_PROFILES:-}" ]; then
    die "no profiles: run 'make egress-profiles' or export FLEET_WIFI_FALLBACK_PROFILES"
  fi
  export FLEET_WIFI_FALLBACK_PROFILES
  python3 - <<'PY' || exit 1
import json, os, sys
raw = os.environ.get("FLEET_WIFI_FALLBACK_PROFILES", "")
try:
    profiles = json.loads(raw)
except Exception as exc:
    print(f"egress-rescue: FLEET_WIFI_FALLBACK_PROFILES is not valid JSON: {exc}", file=sys.stderr)
    sys.exit(1)
if not isinstance(profiles, list) or not profiles:
    print("egress-rescue: FLEET_WIFI_FALLBACK_PROFILES must be a non-empty JSON list", file=sys.stderr)
    sys.exit(1)
for p in profiles:
    if not isinstance(p, dict) or not p.get("ssid") or len(str(p.get("psk", ""))) < 8:
        print("egress-rescue: each profile needs ssid and a psk of at least 8 chars", file=sys.stderr)
        sys.exit(1)
print("egress-rescue: profiles = " + ", ".join(str(p["ssid"]) for p in profiles), file=sys.stderr)
PY
  export FLEET_WIFI_FALLBACK_PROFILES
}

pb() {
  local inv="$1"; shift
  local -a args=(ansible-playbook -i "$ROOT/inventory.ini")
  if [ "$inv" = "lan" ]; then
    need_lan
    args+=(-i "$LAN_INV")
  fi
  args+=("$ROOT/$PLAYBOOK" "$@")
  "${args[@]}"
}

run_check() {
  local limit="$1"
  need_profiles
  info "check (limit=$limit, activate=$ACTIVATE)"
  pb lan --limit "$limit" --tags bootstrap --check --diff \
    -e "fleet_egress_fallback_activate=$ACTIVATE" \
    -e "fleet_egress_fallback_key_mgmt=$KEY_MGMT"
}

run_apply() {
  local limit="$1"
  need_profiles
  if [ "$DO_CHECK" = 1 ]; then
    run_check "$limit"
  fi
  info "apply (limit=$limit, activate=$ACTIVATE)"
  pb lan --limit "$limit" --tags bootstrap \
    -e "fleet_egress_fallback_activate=$ACTIVATE" \
    -e "fleet_egress_fallback_key_mgmt=$KEY_MGMT"
}

init_profiles() {
  local file="$PROFILES_FILE"
  local psk_shared psk_pixel
  read -rsp 'PSK for fleet and fleet-7a: ' psk_shared; echo
  read -rsp 'PSK for Pixel_9040: ' psk_pixel; echo
  mkdir -p "$(dirname "$file")"
  chmod 700 "$(dirname "$file")" 2>/dev/null || true
  [ -n "$psk_shared" ] || { echo "PSK for fleet must not be empty" >&2; exit 1; }
  [ -n "$psk_pixel" ] || { echo "PSK for Pixel_9040 must not be empty" >&2; exit 1; }
  umask 077
  FEF_PSK_SHARED="$psk_shared" FEF_PSK_PIXEL="$psk_pixel" python3 - "$file" <<'PY'
import json, os, sys
from pathlib import Path
out = Path(sys.argv[1])
psk_shared = os.environ["FEF_PSK_SHARED"]
psk_pixel = os.environ["FEF_PSK_PIXEL"]
profiles = [
    {"ssid": "fleet-7a", "key_mgmt": "psk", "psk": psk_shared},
    {"ssid": "fleet", "key_mgmt": "psk", "psk": psk_shared},
    {"ssid": "Pixel_9040", "key_mgmt": "psk", "psk": psk_pixel},
]
tmp = out.with_suffix(".tmp")
tmp.write_text(json.dumps(profiles, indent=1) + "\n")
tmp.chmod(0o600)
tmp.replace(out)
print(f"wrote {out} (0600)")
PY
  unset psk_shared psk_pixel
}

case "$CMD" in
  discover)
    info "discovering Hermes nodes on the current LAN"
    python3 "$ROOT/scripts/fleet/fleet_lan_inventory.py" --write "$LAN_INV" --known-hosts "$KNOWN_HOSTS"
    info "wrote $LAN_INV"
    ;;

  check)
    run_check "$(normalize_limit "$LIMIT")"
    ;;

  canary)
    need_lan
    require_lan_host "$HOST"
    info "canary host: $HOST"
    run_apply "$HOST"
    info "canary done. Verify with: make egress-verify LIMIT=$HOST"
    ;;

  apply)
    need_lan
    LIMIT="$(normalize_limit "$LIMIT")"
    info "LAN-reachable hosts: $LIMIT"
    run_apply "$LIMIT"
    info "bootstrap done. If management was over the dead WiFi, join Pixel_9040 now,"
    info "then run: make egress-verify"
    ;;

  verify|status)
    info "verify (inventory=$INVENTORY, limit=$LIMIT)"
    if [ "$INVENTORY" = "main" ]; then
      pb main --limit "$LIMIT" --tags verify \
        -e fleet_egress_fallback_manage_profile=false
    else
      LIMIT="$(normalize_limit "$LIMIT")"
      info "LAN-reachable hosts: $LIMIT"
      pb lan --limit "$LIMIT" --tags verify \
        -e fleet_egress_fallback_manage_profile=false
    fi
    ;;

  rollback)
    info "rollback (inventory=$INVENTORY, limit=$LIMIT)"
    if [ "$INVENTORY" = "lan" ]; then
      LIMIT="$(normalize_limit "$LIMIT")"
      info "LAN-reachable hosts: $LIMIT"
      pb lan --limit "$LIMIT" --tags rollback \
        -e fleet_egress_fallback_state=absent
    else
      pb main --limit "$LIMIT" --tags rollback \
        -e fleet_egress_fallback_state=absent
    fi
    ;;

  all)
    info "discovering Hermes nodes on the current LAN"
    python3 "$ROOT/scripts/fleet/fleet_lan_inventory.py" --write "$LAN_INV" --known-hosts "$KNOWN_HOSTS"
    require_lan_host "$HOST"
    run_apply "$HOST"
    LIMIT="$(normalize_limit "$LIMIT")"
    REST="$(drop_host_from_limit "$HOST" "$LIMIT")"
    if [ -n "$REST" ]; then
      info "LAN-reachable hosts (canary excluded): $REST"
      run_apply "$REST"
    fi
    info "bootstrap complete. Join Pixel_9040, then run: make egress-verify"
    ;;

  profiles)
    init_profiles
    ;;

  help|-h|--help|*)
    usage
    ;;
esac
