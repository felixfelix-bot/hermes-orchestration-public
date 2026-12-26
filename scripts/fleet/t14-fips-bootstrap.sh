#!/usr/bin/env bash
# t14-fips-bootstrap.sh - onboard THIS host into the private FIPS mesh as a
# non-fleet peer (ADR-018). THIN WRAPPER: it syncs the merged config-as-code from
# the controller and runs the tested playbook-fips-peers.yml, then verifies.
# It does NOT re-implement FIPS (that would drift from role 03-fips-mesh).
#
# Usage (on the peer, with sudo):
#   sudo bash ~/hermes-orchestration/scripts/fleet/t14-fips-bootstrap.sh
#     --controller <ssh>     controller ssh target (default operator@example.com)
#     --retire-netbird       disable+stop NetBird (opt-in; gated on the T14 verify)
#     --no-netbird-retire    never touch NetBird (skip the prompt too)
#     --yes                  non-interactive; still does NOT retire NetBird
#     --skip-sync            use the local repo copy (no controller sync)
#     -h|--help              this help
set -uo pipefail

# Controller candidates (first reachable wins). <.fips> works off-LAN; the mDNS
# name works on-LAN. Override with --controller or FIPS_CONTROLLER.
CONTROLLERS_DEFAULT="operator@example.com operator@example.com"
CONTROLLER="${FIPS_CONTROLLER:-}"
REPO_REMOTE="~/hermes-orchestration"
RETIRE="ask"      # ask | yes | no
ASSUME_YES=0
SKIP_SYNC=0
PATHS="roles/03-fips-mesh roles/69-fleet-ssh-mesh state/fleet inventory.ini playbook-fips-peers.yml"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --controller) CONTROLLER="$2"; shift 2;;
    --retire-netbird) RETIRE="yes"; shift;;
    --no-netbird-retire) RETIRE="no"; shift;;
    --yes) ASSUME_YES=1; shift;;
    --skip-sync) SKIP_SYNC=1; shift;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

if [ "$(id -u)" != 0 ]; then
  echo "t14-fips-bootstrap: re-executing with sudo..."
  exec sudo -E bash "$0" "$@"
fi

TARGET_USER="${SUDO_USER:-${USER:-root}}"
USER_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
[ -n "${USER_HOME:-}" ] || USER_HOME="$HOME"
REPO="$USER_HOME/hermes-orchestration"
log(){ printf '\n===== %s =====\n' "$*"; }
# SSH must run as the INVOKING user (its keys + known_hosts live there); root has
# none. accept-new trusts the controller's mDNS host key on first use (the IP may
# be trusted but the .local name is not).
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new)
asuser(){ sudo -u "$TARGET_USER" -H "$@"; }

log "Preflight"
for b in ansible-playbook ssh tar git; do
  command -v "$b" >/dev/null 2>&1 || { echo "ERROR: missing tool '$b'" >&2; exit 1; }
done
hostn="$(hostname)"
echo "host=$hostn user=$TARGET_USER home=$USER_HOME repo=$REPO controller=${CONTROLLER:-auto}"
case "$hostn" in T14Gen5*) ;; *) echo "WARN: hostname '$hostn' is not T14Gen5" >&2;; esac
# Resolve the controller only when we will actually sync config-as-code.
if [ "$SKIP_SYNC" = 0 ]; then
  resolved=""
  for c in ${CONTROLLER:-$CONTROLLERS_DEFAULT}; do
    if asuser ssh "${SSH_OPTS[@]}" "$c" true 2>/dev/null; then resolved="$c"; break; fi
  done
  if [ -z "$resolved" ]; then
    echo "ERROR: cannot reach a controller (${CONTROLLER:-$CONTROLLERS_DEFAULT}) as $TARGET_USER" >&2
    exit 1
  fi
  CONTROLLER="$resolved"
  echo "controller resolved: $CONTROLLER"
else
  echo "controller check skipped (--skip-sync)"
fi

mkdir -p "$REPO"
if [ "$SKIP_SYNC" = 0 ]; then
  log "Sync config-as-code from $CONTROLLER (origin/master)"
  if asuser ssh "${SSH_OPTS[@]}" "$CONTROLLER" "git -C $REPO_REMOTE archive --format=tar origin/master $PATHS" | tar -x -C "$REPO"; then
    chown -R "$TARGET_USER":"$TARGET_USER" "$REPO" 2>/dev/null || true
    echo "synced roles + roster into $REPO"
  else
    echo "ERROR: config sync failed" >&2; exit 1
  fi
fi
[ -f "$REPO/playbook-fips-peers.yml" ] || { echo "ERROR: $REPO/playbook-fips-peers.yml missing" >&2; exit 1; }

log "Converge FIPS mesh (role 03-fips-mesh)"
( cd "$REPO" && ansible-playbook -i inventory.ini playbook-fips-peers.yml ) \
  || { echo "ERROR: converge failed" >&2; exit 1; }
chown "$TARGET_USER":"$TARGET_USER" "$USER_HOME/.ssh/config" 2>/dev/null || true

ok=1
log "Verify T14"
systemctl is-active --quiet fips && echo "  fips: active" || { echo "  fips: NOT active"; ok=0; }
getent ahostsv6 node-a.fips >/dev/null 2>&1 && echo "  node-a.fips: resolves" || { echo "  node-a.fips: does NOT resolve"; ok=0; }
grep -q "ANSIBLE MANAGED fips ssh aliases" "$USER_HOME/.ssh/config" 2>/dev/null && echo "  .fips aliases: present" || { echo "  .fips aliases: MISSING"; ok=0; }
if asuser ssh -F "$USER_HOME/.ssh/config" "${SSH_OPTS[@]}" node-a hostname >/dev/null 2>&1; then
  echo "  ssh node-a: OK"
else
  echo "  ssh node-a: FAILED"; ok=0
fi

log "Verify the fleet from this host (over .fips; non-fatal)"
ids="$(python3 -c 'import json,sys;print(" ".join(n["id"] for n in json.load(open(sys.argv[1]))["nodes"]))' "$REPO/state/fleet/nodes.json" 2>/dev/null || true)"
if [ -z "$ids" ]; then
  echo "  (could not read node ids; skipping)"
else
  for id in $ids; do
    if asuser ssh -F "$USER_HOME/.ssh/config" "${SSH_OPTS[@]}" "$id" hostname >/dev/null 2>&1; then
      printf '  %-14s OK\n' "$id"
    else
      printf '  %-14s unreachable\n' "$id"
    fi
  done
fi

if [ "$ok" = 1 ]; then
  do_retire=0
  if [ "$RETIRE" = "yes" ]; then do_retire=1
  elif [ "$RETIRE" = "ask" ] && [ "$ASSUME_YES" = 0 ]; then
    read -r -p $'\nRetire NetBird on this host (disable+stop)? [y/N] ' a
    case "$a" in y|Y) do_retire=1;; esac
  fi
  if [ "$do_retire" = 1 ]; then
    if systemctl disable --now netbird >/dev/null 2>&1; then echo "NetBird retired (disabled+stopped)"; else echo "NetBird retire failed (leaving as-is)"; fi
  else
    echo "NetBird left as-is (fallback retained)."
  fi
else
  echo "FIPS verify incomplete; NOT offering NetBird retire (keep the fallback)."
fi

log "Summary"
if [ "$ok" = 1 ]; then echo "T14 FIPS bootstrap: OK"; exit 0; else echo "T14 FIPS bootstrap: INCOMPLETE - see above"; exit 1; fi
