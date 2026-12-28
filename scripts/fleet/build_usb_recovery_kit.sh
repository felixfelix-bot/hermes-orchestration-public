#!/usr/bin/env bash
# build_usb_recovery_kit.sh — assemble the public-key-only USB recovery kit.
#
# Usage: build_usb_recovery_kit.sh [OUT_DIR]     (default: dist/usb-recovery-kit)
#
# Collected public keys:
#   - local operator keys: ~/.ssh/id_ed25519.pub, ~/.ssh/id_rsa.pub
#   - node-f fleet key: fetched over ssh (skip with SKIP_REMOTE_KEYS=1)
#   - extra files via KEYS_FILES=file1:file2 (overrides the default list)
#
# The kit NEVER contains private keys, restic passwords, FIPS material or
# tokens: every input is validated as a complete OpenSSH public key (strict
# type-first record, base64 blob embedding the type, and ssh-keygen must accept
# the full key layout), and any file containing "PRIVATE KEY" is rejected.
# The kit is built into a fresh temporary directory and swapped into OUT with
# the previous kit renamed aside first and restored on failure; stale files
# (e.g. a previously placed secret) cannot survive a rebuild.
set -euo pipefail

OUT="${1:-dist/usb-recovery-kit}"
REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"

for tool in python3 ssh-keygen; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "build_usb_recovery_kit: $tool is required" >&2
    exit 2
  fi
done

TMP_KEYS="$(mktemp)"
TMP_REMOTE="$(mktemp)"
OUT_TMP=""
OLD_BACKUP=""
cleanup() {
  rm -f "$TMP_KEYS" "$TMP_REMOTE" 2>/dev/null || true
  if [ -n "$OUT_TMP" ]; then
    rm -rf "$OUT_TMP" 2>/dev/null || true
  fi
  if [ -n "$OLD_BACKUP" ] && [ ! -e "$OUT" ] && [ -e "$OLD_BACKUP" ]; then
    mv "$OLD_BACKUP" "$OUT" 2>/dev/null || true
  fi
  return 0
}
trap cleanup EXIT

# validate_bundle_key LINE -> prints "TYPE BLOB" and exits 0 only for a strict
# OpenSSH public key record (type first field, valid blob embedding the type,
# accepted by ssh-keygen). Mirrors recover_hermes_access.sh.
validate_bundle_key() {
  local line="$1" id
  if ! id="$(python3 - "$line" <<'PY'
import base64, struct, sys

types = {
    "ssh-ed25519", "ssh-rsa", "ssh-dss",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "operator@example.com", "operator@example.com",
}
fields = sys.argv[1].strip().split()
if len(fields) < 2 or fields[0] not in types:
    sys.exit(1)
key_type, blob = fields[0], fields[1]
try:
    raw = base64.b64decode(blob, validate=True)
except Exception:
    sys.exit(1)
if len(raw) < 4:
    sys.exit(1)
n = struct.unpack(">I", raw[:4])[0]
if n != len(key_type) or raw[4:4 + n].decode("ascii", "replace") != key_type:
    sys.exit(1)
print(key_type, blob)
PY
)"; then
    return 1
  fi
  if ! printf '%s\n' "$line" | ssh-keygen -lf - >/dev/null 2>&1; then
    return 1
  fi
  printf '%s\n' "$id"
}

KEYS_SRC=()
if [ -n "${KEYS_FILES:-}" ]; then
  IFS=: read -r -a KEYS_SRC <<<"$KEYS_FILES"
else
  for k in "$HOME/.ssh/id_ed25519.pub" "$HOME/.ssh/id_rsa.pub"; do
    [ -f "$k" ] && KEYS_SRC+=("$k")
  done
  if [ "${SKIP_REMOTE_KEYS:-0}" != "1" ]; then
    if timeout 20 ssh -o BatchMode=yes node-f 'cat ~/.ssh/id_ed25519.pub' >"$TMP_REMOTE" 2>/dev/null; then
      if grep -q "PRIVATE KEY" "$TMP_REMOTE"; then
        echo "refusing: node-f public key file contains private key material" >&2
        exit 3
      fi
      if ! grep -Ev '^[[:space:]]*(#|$)' "$TMP_REMOTE" | grep -q .; then
        echo "refusing: fetched node-f key file has no public key records" >&2
        exit 3
      fi
      KEYS_SRC+=("$TMP_REMOTE")
    else
      echo "warning: could not fetch node-f fleet public key; kit will omit it" >&2
    fi
  fi
fi

for k in "${KEYS_SRC[@]}"; do
  [ -f "$k" ] || { echo "refusing: key file not found: $k" >&2; exit 3; }
  if grep -q "PRIVATE KEY" "$k"; then
    echo "refusing: private key material in $k; only public keys belong in the USB kit" >&2
    exit 3
  fi
  grep -Ev '^[[:space:]]*(#|$)' "$k" >>"$TMP_KEYS" || true
done
[ -s "$TMP_KEYS" ] || { echo "refusing: no public keys collected" >&2; exit 3; }

# Validate every record and dedupe by normalized "TYPE BLOB".
declare -A SEEN=()
LINES=()
IDS=()
while IFS= read -r line; do
  line="${line%$'\r'}"
  if ! id="$(validate_bundle_key "$line")"; then
    echo "refusing: invalid public key record: ${line:0:48}..." >&2
    exit 3
  fi
  if [ -n "${SEEN[$id]:-}" ]; then
    continue
  fi
  SEEN["$id"]=1
  LINES+=("$id")
  IDS+=("$id")
done < "$TMP_KEYS"
[ "${#LINES[@]}" -gt 0 ] || { echo "refusing: no valid public keys" >&2; exit 3; }

mkdir -p "$(dirname "$OUT")"
OUT_TMP="$(mktemp -d "$(dirname "$OUT")/.usb-kit-tmp.XXXXXX")"
cp "$REPO_ROOT/scripts/fleet/recover_hermes_access.sh" "$OUT_TMP/recover_hermes_access.sh"
chmod 0755 "$OUT_TMP/recover_hermes_access.sh"
cp "$REPO_ROOT/scripts/fleet/usb-recovery-kit/Makefile" "$OUT_TMP/Makefile"
chmod 0644 "$OUT_TMP/Makefile"
cp "$REPO_ROOT/scripts/fleet/usb-recovery-kit/collect_diagnostics.sh" "$OUT_TMP/collect_diagnostics.sh"
chmod 0755 "$OUT_TMP/collect_diagnostics.sh"
cp "$REPO_ROOT/docs/runbooks/USB-RECOVERY-KIT.md" "$OUT_TMP/README-RECOVERY.md"

: > "$OUT_TMP/authorized_keys.hermes"
for i in "${!LINES[@]}"; do
  printf '%s\n' "${LINES[$i]}" >> "$OUT_TMP/authorized_keys.hermes"
done
chmod 0644 "$OUT_TMP/authorized_keys.hermes"

(cd "$OUT_TMP" && sha256sum Makefile recover_hermes_access.sh collect_diagnostics.sh README-RECOVERY.md authorized_keys.hermes >SHA256SUMS)

# Staged swap with rollback: old kit renamed aside, new kit moved in, old removed.
if [ -e "$OUT" ] || [ -L "$OUT" ]; then
  OLD_BACKUP="${OUT}.old.$$"
  rm -rf "$OLD_BACKUP"
  mv "$OUT" "$OLD_BACKUP"
fi
if ! mv "$OUT_TMP" "$OUT"; then
  if [ -n "$OLD_BACKUP" ] && [ -e "$OLD_BACKUP" ]; then
    mv "$OLD_BACKUP" "$OUT" || true
    OLD_BACKUP=""
  fi
  echo "build_usb_recovery_kit: failed to install kit at $OUT (previous kit restored)" >&2
  exit 1
fi
OUT_TMP=""
if [ -n "$OLD_BACKUP" ]; then
  rm -rf "$OLD_BACKUP"
  OLD_BACKUP=""
fi

echo "kit ready: $OUT"
echo "  keys: $(wc -l < "$OUT/authorized_keys.hermes")"
echo "  checksums: $OUT/SHA256SUMS"
