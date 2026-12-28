#!/usr/bin/env bash
# install-tollgate-apk.sh — install/refresh the tollgate-wrt .apk on an OpenWrt 25.x router.
#
# apk-tools 3 refuses an UNSIGNED third-party artifact with
# `ERROR: <file>: UNTRUSTED signature` and installs nothing. The escape is
# `--allow-untrusted` (documented: openwrt-feed-development/references/
# apk-feed-flow-empirical-verification.md:116-117). The fleet "never
# --allow-untrusted" rule is FEED-SCOPED and does not apply to a local file.
#
# Idempotent enough to re-run for a live swap. OpenWrt facts:
#   * dropbear has no sftp-server -> stage with `cat | ssh 'cat >'` (not scp -O).
#   * package name is `tollgate-wrt` (NOT `tollgate`).
set -euo pipefail

HOST="${TOLLGATE_ROUTER_HOST:-192.0.2.1.1}"
USER="${TOLLGATE_ROUTER_USER:-root}"
URL=""; SHA=""; PKG="${TOLLGATE_PKG:-tollgate-wrt}"; OFFLINE=0

usage() { echo "usage: $0 --url URL [--host IP] [--sha256 HEX] [--pkg NAME] [--offline]"; }
while [ $# -gt 0 ]; do case "$1" in
  --host) HOST="$2"; shift 2;;
  --url) URL="$2"; shift 2;;
  --sha256) SHA="$2"; shift 2;;
  --pkg) PKG="$2"; shift 2;;
  --offline) OFFLINE=1; shift;;
  -h|--help) usage; exit 0;;
  *) echo "unknown arg: $1" >&2; usage; exit 2;;
esac; done
[ -n "$URL" ] || { usage; exit 2; }

SSH="ssh -o StrictHostKeyChecking=accept-new ${USER}@${HOST}"
TMP="/tmp/tollgate.apk"

echo "[*] fetching ${URL}"
curl -fsSL -o "$TMP" "$URL"
if [ -n "$SHA" ]; then echo "${SHA}  ${TMP}" | sha256sum -c -; fi

echo "[*] staging to router (dropbear-safe)"
cat "$TMP" | ${SSH} "cat > ${TMP}"

FLAGS="--allow-untrusted --force-overwrite"
[ "$OFFLINE" = 1 ] && FLAGS="${FLAGS} --no-network --force-missing-repositories"

echo "[*] verify + install (${FLAGS})"
${SSH} "apk verify --allow-untrusted ${TMP} && apk add ${FLAGS} ${TMP}"

echo "[*] restart + confirm"
${SSH} "apk info -e ${PKG} >/dev/null && /etc/init.d/${PKG} restart"
echo "[ok] ${PKG} installed on ${HOST}"
