#!/usr/bin/env bash
# Bootstrap SSH access to the Hetzner MPTCP server, then install fleet keys.
#
# This is intentionally interactive only for the one-time ssh-copy-id step.
# Set MPTCP_BOOTSTRAP=0 for a non-interactive check (CI/preflight).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MPTCP_SSH_HOST:-167.235.218.44}"
USER="${MPTCP_SSH_USER:-root}"
KEY="${MPTCP_SSH_KEY:-$HOME/.ssh/id_ed25519}"
PUB="${KEY}.pub"
EXPECTED_FP="${MPTCP_HOST_KEY_FP:-SHA256:fDhkpwkPVe9sscuggblIGqHKxWLzJrkCetXamMU0gyE}"
BOOTSTRAP="${MPTCP_BOOTSTRAP:-auto}"

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
say() { printf '==> %s\n' "$*"; }

[ -f "$KEY" ] || die "SSH private key not found: $KEY"
[ -f "$PUB" ] || die "SSH public key not found: $PUB"

command -v ssh-keyscan >/dev/null || die "ssh-keyscan is required"
command -v ssh-keygen >/dev/null || die "ssh-keygen is required"
command -v ansible-playbook >/dev/null || die "ansible-playbook is required"

say "Verifying the Hetzner host key for $HOST"
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
ssh-keyscan -t ed25519 "$HOST" >"$tmp" 2>/dev/null || die "Could not read the host key from $HOST"
actual_fp="$(ssh-keygen -lf "$tmp" | awk '{print $2; exit}')"
[ "$actual_fp" = "$EXPECTED_FP" ] || die \
  "Host-key mismatch for $HOST: expected $EXPECTED_FP, got $actual_fp. Refusing to continue."

mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
touch "$HOME/.ssh/known_hosts"
chmod 600 "$HOME/.ssh/known_hosts"

known_line="$(ssh-keygen -F "$HOST" 2>/dev/null | grep -v '^#' | head -1 || true)"
if [ -z "$known_line" ]; then
  say "Adding the verified host key to ~/.ssh/known_hosts"
  cat "$tmp" >>"$HOME/.ssh/known_hosts"
else
  known_fp="$(printf '%s\n' "$known_line" | ssh-keygen -lf - | awk '{print $2; exit}')"
  [ "$known_fp" = "$EXPECTED_FP" ] || die \
    "~/.ssh/known_hosts has a different key for $HOST ($known_fp). Refusing to continue."
fi

say "Testing controller key authorization on $USER@$HOST"
if ssh -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=10 \
  -i "$KEY" "$USER@$HOST" 'id -un' >/dev/null 2>&1; then
  say "Key authorization is already working"
else
  printf 'The controller key is not authorized for %s@%s.\n' "$USER" "$HOST" >&2
  printf 'Public key to add: %s\n' "$PUB" >&2
  printf 'Fingerprint: %s\n' "$(ssh-keygen -lf "$PUB" | awk '{print $2; exit}')" >&2
  if [ "$BOOTSTRAP" = "0" ] || [ ! -t 0 ]; then
    cat >&2 <<EOF

Non-interactive mode: add this public key to $USER@$HOST once, or run this
target from an interactive terminal so it can invoke ssh-copy-id:

  ssh-copy-id -i $PUB $USER@$HOST

Then rerun:

  make mptcp-server-access
EOF
    exit 1
  fi
  command -v ssh-copy-id >/dev/null || die \
    "ssh-copy-id is not installed; add $PUB to $USER@$HOST manually."
  say "Running one-time ssh-copy-id; you may be prompted for the $USER password"
  ssh-copy-id -o StrictHostKeyChecking=yes -i "$PUB" "$USER@$HOST" || die \
    "ssh-copy-id failed; add the key via the Hetzner console and rerun."
  ssh -o BatchMode=yes -o IdentitiesOnly=yes -o ConnectTimeout=10 \
    -i "$KEY" "$USER@$HOST" 'id -un' >/dev/null 2>&1 || die \
    "Key still rejected after ssh-copy-id"
fi

say "Running the Ansible fleet-key rollout"
cd "$ROOT"
exec ansible-playbook -i inventory.ini playbook-mptcp-server-access.yml \
  -e "ansible_user=$USER" \
  -e "ansible_ssh_private_key_file=$KEY"
