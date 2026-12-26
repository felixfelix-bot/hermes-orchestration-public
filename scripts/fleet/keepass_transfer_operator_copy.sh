#!/usr/bin/env bash
# keepass_transfer_operator_copy.sh — copy the retained operator .kdbx from the
# authority machine to a local dir, lock down permissions, and verify it opens.
#
# Run ON THE OPERATOR DEVICE. The ~/backups ownership fix needs your password
# (this script does not run sudo).
#
# Usage: keepass_transfer_operator_copy.sh [--dest DIR] [--src HOST:path]
set -euo pipefail

HOST="${HOST:-fleet@198.51.100.101.9}"
SRC_PATH="/home/fleet/backups/keepass-operator/openrouter-2026-09-27-for-operator.kdbx"
DEST="${HOME}/backups"
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST="$2"; shift 2;;
    --src)  SRC_PATH="$2"; shift 2;;
    *) shift;;
  esac
done

if [ ! -w "$DEST" ]; then
  echo "ERROR: $DEST is not writable by $(id -un)." >&2
  echo "Fix ownership first:  sudo chown \"\$USER:\$USER\" \"$DEST\" && sudo chmod 700 \"$DEST\"" >&2
  exit 1
fi

BASE="$(basename "$SRC_PATH")"
echo "copying $HOST:$SRC_PATH -> $DEST/$BASE"
scp -q "${HOST}:${SRC_PATH}" "$DEST/"
chmod 600 "$DEST/$BASE"

echo "restoring 600 on the source"
ssh -o BatchMode=yes "${HOST}" "chmod 600 '$(dirname "$SRC_PATH")'/*.kdbx"

# Verify it opens, without echoing the master.
MASTER="$(ssh -o BatchMode=yes "${HOST}" \
  'python3 ~/.hermes/scripts/fleet_secret.py get keepass' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("operator_master") or d.get("entries",{}).get("operator_master",""))')"
if [ -z "$MASTER" ]; then
  echo "WARN: could not retrieve operator_master; skipping open test" >&2
else
  n="$(printf '%s\n' "$MASTER" | keepassxc-cli ls -q "$DEST/$BASE" 2>/dev/null | wc -l)"
  if [ "$n" -gt 0 ]; then
    echo "OK: opens with operator_master ($n entries) -> $DEST/$BASE"
  else
    echo "ERROR: copy did not open with operator_master" >&2
    exit 1
  fi
fi
