#!/usr/bin/env bash
# e750_ssh_lockdown.sh — make the E750 SSH key-only.
#
# Ensures the dedicated T14 key is present, preserves the fleet public keys
# installed by the test framework, disables password/none auth, and proves the
# key still works. Run it while the current password or key access is available.
#
# Env:
#   E750_HOST          default 192.0.2.8.1
#   E750_JUMP          optional jump host (e.g. node-f or root@192.0.2.50.1)
#   MT6000_KEY         key for the jump host; for node-f use ~/.ssh/id_ed25519
#   E750_SSH_PASSWORD  current password (sshpass) for the initial key check
#   E750_SSH_KEY       dedicated E750 private key
#   E750_KNOWN_HOSTS   default /tmp/e750-known-hosts
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${E750_HOST:-192.0.2.8.1}"
JUMP="${E750_JUMP:-}"
MT6000_KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"
KEY="${E750_SSH_KEY:-$HOME/.ssh/hermes_e750_ed25519}"
PUBKEY="${E750_PUBKEY:-$ROOT/files/e750/t14-e750-ed25519.pub}"
KNOWN="${E750_KNOWN_HOSTS:-/tmp/e750-known-hosts}"
CURRENT_PASSWORD="${E750_SSH_PASSWORD:-}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile="$KNOWN")
PROXY=()
if [ -n "$JUMP" ]; then
  PROXY=(-o "ProxyCommand=ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile=/tmp/fleet-known-hosts -i $MT6000_KEY -W %h:%p $JUMP")
fi

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -f "$PUBKEY" ] || die "public key not found: $PUBKEY"
grep -q '^ssh-ed25519 ' "$PUBKEY" || die "$PUBKEY is not an ed25519 public key"
grep -q 't14-e750' "$PUBKEY" || die "$PUBKEY is not the T14 E750 key"
[ -f "$KEY" ] || die "private key not found: $KEY (generate it on T14)"
key_fp="$(ssh-keygen -yf "$KEY" | ssh-keygen -lf - | awk '{print $2}')"
pub_fp="$(ssh-keygen -lf "$PUBKEY" | awk '{print $2}')"
[ "$key_fp" = "$pub_fp" ] || die "$KEY does not match $PUBKEY"

rsh_current() {
  if [ -n "$CURRENT_PASSWORD" ]; then
    sshpass -p "$CURRENT_PASSWORD" ssh "${SSH_OPTS[@]}" -o BatchMode=no "${PROXY[@]}" -o PubkeyAuthentication=no -o IdentityAgent=none "root@$HOST" "$@"
  else
    ssh "${SSH_OPTS[@]}" "${PROXY[@]}" -o PubkeyAuthentication=no -o IdentityAgent=none "root@$HOST" "$@"
  fi
}
rsh_key() { ssh "${SSH_OPTS[@]}" "${PROXY[@]}" -o IdentitiesOnly=yes -o IdentityAgent=none -i "$KEY" "root@$HOST" "$@"; }

say "installing the T14 key on $HOST"
rsh_current 'umask 077; mkdir -p /root/.ssh; touch /etc/dropbear/authorized_keys; key="$(cat)"; grep -qxF "$key" /etc/dropbear/authorized_keys || printf "%s\n" "$key" >> /etc/dropbear/authorized_keys; cp /etc/dropbear/authorized_keys /root/.ssh/authorized_keys; chmod 600 /etc/dropbear/authorized_keys /root/.ssh/authorized_keys' <"$PUBKEY"

say "testing the new key before disabling passwords"
rsh_key 'echo NEW_KEY_OK as $(id -un)' || die "new key cannot log in — passwords left enabled"

say "disabling password / none authentication"
rsh_key 'set -e
uci set dropbear.main.PasswordAuth="off"
uci set dropbear.main.RootPasswordAuth="off"
uci set dropbear.main.enable="1"
uci commit dropbear
/etc/init.d/dropbear restart >/dev/null 2>&1
sleep 2
echo "PasswordAuth=$(uci -q get dropbear.main.PasswordAuth) RootPasswordAuth=$(uci -q get dropbear.main.RootPasswordAuth)"'

say "verifying the key still works"
rsh_key 'echo LOGIN_OK as $(id -un)' || die "T14 key failed after lockdown"

say "verifying passwordless/none auth is rejected"
if rsh_current 'true' >/dev/null 2>&1; then
  die "passwordless/none auth still works"
fi

say "done — only the T14 key can open an E750 SSH session"
