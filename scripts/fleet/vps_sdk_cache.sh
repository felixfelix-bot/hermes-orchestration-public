#!/usr/bin/env bash
# vps_sdk_cache.sh — pre-pull OpenWrt SDK images on a build VPS (Phase V2.1).
#
# Keeps SDK builds off the metered LAN: the build hosts (node-c,
# node-d) carry the image cache, so a build never pulls on a LAN node.
# Idempotent; safe to re-run. The VPS's own bandwidth is used, not the gateway's.
#
# Usage: vps_sdk_cache.sh <ssh-target> [target...]
#   vps_sdk_cache.sh debian@203.0.113.128.219
# Env: SDK_VERSION (default 25.12.0), VPS_KEY (default ~/.ssh/id_hermes_vps)
set -euo pipefail

SSH_TARGET="${1:?usage: vps_sdk_cache.sh <ssh-target> [targets...]}"; shift || true
TARGETS=("$@"); [ "${#TARGETS[@]}" -eq 0 ] && TARGETS=(mediatek-filogic ath79-generic ramips-mt7621)
VER="${SDK_VERSION:-25.12.0}"
KEY="${VPS_KEY:-$HOME/.ssh/id_hermes_vps}"

SSH=(ssh -o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=10 -i "$KEY" "$SSH_TARGET")

if ! "${SSH[@]}" "command -v docker >/dev/null"; then
  echo "[sdk-cache] ERROR: docker not available on $SSH_TARGET" >&2
  exit 1
fi

for t in "${TARGETS[@]}"; do
  img="openwrt/sdk:${t}-${VER}"
  printf '[sdk-cache] %s <- %s ... ' "$SSH_TARGET" "$img"
  if "${SSH[@]}" "docker image inspect '$img' >/dev/null 2>&1"; then
    echo "cached"
  else
    "${SSH[@]}" "docker pull -q '$img' >/dev/null"
    echo "pulled"
  fi
done

"${SSH[@]}" "docker images --format '{{.Repository}}:{{.Tag}} {{.Size}}' | grep '^openwrt/sdk' || true"
echo "[sdk-cache] done on $SSH_TARGET"
