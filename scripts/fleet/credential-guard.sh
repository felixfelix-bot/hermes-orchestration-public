#!/usr/bin/env bash
# credential-guard.sh — daily credential-identity guard (see credential_guard.py).
# Fails (non-zero) and writes ~/.hermes/bot/credential_guard_alert.json when the
# fleet would push with a non-fleet (denylisted) GitHub identity.
set -uo pipefail
export LC_ALL=C LANG=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for c in "$SCRIPT_DIR/credential_guard.py" \
         "$HOME/.hermes/scripts/credential_guard.py"; do
  if [ -f "$c" ]; then
    exec python3 "$c"
  fi
done
echo "credential-guard: credential_guard.py not found" >&2
exit 1
