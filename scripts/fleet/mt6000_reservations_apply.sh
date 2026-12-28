#!/usr/bin/env bash
# mt6000_reservations_apply.sh — apply central DHCP reservations + DNS names.
#
# Reads `mt6000_dhcp_reservations` from host_vars/mt6000.yml and writes the
# `dhcp.hermes_*` host sections on the MT6000 over SSH (no serial needed).
# Idempotent: stale hermes_* sections are removed first.
#
# Env:
#   MT6000_HOST        default 192.0.2.50.1
#   MT6000_KEY         default ~/.ssh/hermes_mt6000_ed25519
#   MT6000_JUMP        optional jump host (e.g. fleet@192.0.2.2.121)
#   MT6000_KNOWN_HOSTS default /tmp/fleet-known-hosts
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MT6000_HOST:-192.0.2.50.1}"
KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"
[ -f "$KEY" ] || KEY="$HOME/.ssh/id_ed25519"
KNOWN="${MT6000_KNOWN_HOSTS:-/tmp/fleet-known-hosts}"
JUMP="${MT6000_JUMP:-}"
JUMP_ARGS=()
[ -n "$JUMP" ] && JUMP_ARGS=(-J "$JUMP")

RESERVATIONS="$(python3 - "$ROOT/host_vars/mt6000.yml" <<'PY'
import sys
import yaml

doc = yaml.safe_load(open(sys.argv[1])) or {}
rows = doc.get("mt6000_dhcp_reservations") or []
print(";".join(f"{r['name']}|{r['mac']}|{r['ip']}" for r in rows))
PY
)"
DOMAIN="$(python3 -c 'import sys,yaml;d=yaml.safe_load(open(sys.argv[1])) or {};print(d.get("mt6000_dns_domain","lan"))' "$ROOT/host_vars/mt6000.yml")"

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -n "$RESERVATIONS" ] || die "no reservations in host_vars/mt6000.yml"
say "applying $(printf '%s' "$RESERVATIONS" | tr ';' '\n' | grep -c .) reservations (domain $DOMAIN)"

TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
{
  printf 'MT6000_RESERVATIONS=%q\n' "$RESERVATIONS"
  printf 'MT6000_DNS_DOMAIN=%q\n' "$DOMAIN"
  cat <<'EOS'
set -e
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
uci set dhcp.lan.domain="$MT6000_DNS_DOMAIN"
uci commit dhcp
/etc/init.d/dnsmasq restart >/dev/null 2>&1 || /etc/init.d/dnsmasq reload >/dev/null 2>&1 || true
sleep 1
echo "--host entries--"
uci show dhcp | grep -E '^dhcp\.hermes_' | sed -E 's/^(.*mac=).*/\1<set>/' | head -20
echo "--dns checks--"
for _n in t14 t14-wired node-a node-f; do
  if nslookup "$_n.$MT6000_DNS_DOMAIN" 127.0.0.1 >/dev/null 2>&1; then
    echo "$_n.$MT6000_DNS_DOMAIN OK"
  else
    echo "$_n.$MT6000_DNS_DOMAIN FAIL"
  fi
done
EOS
} >"$TMP"

ssh -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new \
    -o UserKnownHostsFile="$KNOWN" "${JUMP_ARGS[@]}" -i "$KEY" "root@$HOST" 'sh -s' <"$TMP"

say "done"
