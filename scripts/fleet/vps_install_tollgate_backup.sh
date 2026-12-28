#!/usr/bin/env bash
# vps_install_tollgate_backup.sh — install the VERSIONED tollgate-backup.sh on the
# TollGate VPS (node-d) over the FIPS mesh.
#
# WHY (2026-10-09): the script writing the 22G /opt/tollgate/backups tree lived
# ONLY on the VPS — not version controlled. The repo held read-only inspectors
# that fetched it, so its bugs (the mints *.db glob that captured nothing; the
# silent SKIP when the grasp source vanished) could not be reviewed or fixed.
# This makes the repo copy the source of truth and converges the VPS to it.
#
# FIPS, not the WAN address: SSH on 203.0.113.128.51 is closed (ICMP still answers).
# FIPS > mDNS per operator policy; NetBird is retired.
# Idempotent: compares md5, copies only on change.
set -euo pipefail

HOST="${TOLLGATE_VPS_HOST:-debian@fd00:db8::1}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/tollgate-backup.sh"
DEST="/usr/local/bin/tollgate-backup.sh"
SSH=(ssh -6 -o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=10)

[ -f "$SRC" ] || { echo "vps_install_tollgate_backup: missing $SRC" >&2; exit 2; }

local_md5=$(md5sum "$SRC" | awk '{print $1}')
remote_md5=$("${SSH[@]}" "$HOST" "sudo md5sum $DEST 2>/dev/null | awk '{print \$1}'" || true)

if [ "$local_md5" = "$remote_md5" ]; then
  echo "tollgate-backup.sh already current on the VPS ($local_md5)"
  exit 0
fi

echo "installing tollgate-backup.sh on the VPS ($remote_md5 -> $local_md5)"
"${SSH[@]}" "$HOST" "sudo tee $DEST >/dev/null && sudo chmod 755 $DEST" < "$SRC"
"${SSH[@]}" "$HOST" "sudo bash -n $DEST && echo REMOTE_SYNTAX_OK"
echo "done"
