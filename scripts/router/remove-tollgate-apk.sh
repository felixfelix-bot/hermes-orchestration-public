#!/usr/bin/env bash
# remove-tollgate-apk.sh — remove the tollgate-wrt package from an OpenWrt 25.x router.
set -euo pipefail
HOST="${TOLLGATE_ROUTER_HOST:-192.0.2.1.1}"
USER="${TOLLGATE_ROUTER_USER:-root}"
PKG="${TOLLGATE_PKG:-tollgate-wrt}"
ssh -o StrictHostKeyChecking=accept-new "${USER}@${HOST}" \
  "/etc/init.d/${PKG} stop 2>/dev/null || true; apk del ${PKG} || true; rm -rf /etc/tollgate; echo '[ok] removed ${PKG}'"
