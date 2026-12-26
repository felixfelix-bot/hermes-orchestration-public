#!/usr/bin/env bash
# scripts/fleet/ssh-drift-check.sh — READ-ONLY keys-only SSH drift check.
#
# Asserts keys-only SSH on every fleet node, snapshots the authorized_keys
# whitelist fingerprint, and with --egress asserts the ONE-WAY invariant:
# a fleet node must NOT be able to reach the operator laptop (t14.fips).
# Exits non-zero on any drift / unreachable node.
#
# Usage: ssh-drift-check.sh [--egress] [--self <id>] [node ...]
#   --self <id>  this host's fleet id; checked locally (no ssh/alias needed) so
#                the check works when run ON a node (e.g. the manager cron).
set -uo pipefail
export PATH="/usr/sbin:/sbin:$PATH"

EGRESS=0
SELF=""
NODES=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --egress) EGRESS=1; shift ;;
    --self)   SELF="${2:-}"; shift 2 ;;
    *)        NODES+=("$1"); shift ;;
  esac
done
if [ "${#NODES[@]}" -eq 0 ]; then
  NODES=(node-a node-b node-f node-e node-g node-c node-d)
fi

SSH=(ssh -o BatchMode=yes -o ConnectTimeout=8)
fail=0

for h in "${NODES[@]}"; do
  if [ -n "$SELF" ] && [ "$h" = "$SELF" ]; then
    eff="$(sudo -n sshd -T 2>/dev/null | grep -Ei '^(passwordauthentication|permitrootlogin|authenticationmethods) ' | sort | tr '\n' ';')"
    kh="$(awk '{print $2}' "$HOME/.ssh/authorized_keys" 2>/dev/null | sort | sha256sum | awk '{print $1}')"
  else
    eff="$("${SSH[@]}" "$h" "sudo -n sshd -T 2>/dev/null | grep -Ei '^(passwordauthentication|permitrootlogin|authenticationmethods) '" 2>/dev/null | sort | tr '\n' ';')"
    kh="$("${SSH[@]}" "$h" "awk '{print \$2}' ~/.ssh/authorized_keys 2>/dev/null | sort | sha256sum" 2>/dev/null | awk '{print $1}')"
  fi
  if [ -z "$eff" ]; then
    printf '%-14s UNREACHABLE\n' "$h"; fail=1; continue
  fi

  status=OK
  grep -q 'passwordauthentication no' <<<"$eff"       || status=DRIFT
  grep -q 'permitrootlogin no' <<<"$eff"              || status=DRIFT
  grep -q 'authenticationmethods publickey' <<<"$eff" || status=DRIFT

  # AUDIT-2026-12-04 H1: a public `22/tcp ALLOW Anywhere` rule means the
  # bootstrap hole was never closed (it defaulted on and was never flipped, so
  # nodes carried it indefinitely). A `22/tcp ... on <iface>` rule is fine —
  # that is the mesh path.
  if [ -n "$SELF" ] && [ "$h" = "$SELF" ]; then
    ufw22="$(sudo -n ufw status 2>/dev/null | awk '/^22\/tcp/ && /ALLOW/ && !/on /')"
  else
    ufw22="$("${SSH[@]}" "$h" "sudo -n ufw status 2>/dev/null | awk '/^22\\/tcp/ && /ALLOW/ && !/on /'" 2>/dev/null)"
  fi
  [ -z "$ufw22" ] || status=DRIFT
  [ "$status" = OK ] || fail=1
  printf '%-14s %-6s %s keys_sha=%s%s\n' "$h" "$status" "$eff" "${kh:0:12}" \
    "${ufw22:+ public_ssh=\"${ufw22%%$'\n'*}\"}"
done

if [ "$EGRESS" = 1 ]; then
  echo "--- one-way invariant (a fleet node must NOT reach t14) ---"
  # Reaching t14.fips must fail (peer fips0 default-drops inbound; sshd is
  # loopback-only). Run the probe locally on this node, or via the observer.
  probe_ok=0
  if [ -n "$SELF" ]; then
    ssh -o BatchMode=yes -o ConnectTimeout=6 t14.fips hostname >/dev/null 2>&1 && probe_ok=1
  else
    "${SSH[@]}" node-a "ssh -o BatchMode=yes -o ConnectTimeout=6 t14.fips hostname" >/dev/null 2>&1 && probe_ok=1
  fi
  if [ "$probe_ok" = 1 ]; then
    printf '%-14s DRIFT (fleet CAN reach t14)\n' t14; fail=1
  else
    printf '%-14s OK (not reachable from the fleet)\n' t14
  fi
fi

echo
if [ "$fail" = 0 ]; then
  echo "ssh-drift-check: OK"
  exit 0
else
  echo "ssh-drift-check: DRIFT/UNREACHABLE detected"
  exit 1
fi
