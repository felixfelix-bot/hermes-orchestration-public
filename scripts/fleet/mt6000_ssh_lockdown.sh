#!/usr/bin/env bash
# mt6000_ssh_lockdown.sh — allow SSH to the MT6000 only with the T14 key.
#
# Installs the dedicated `t14-mt6000-2026` public key as the ONLY authorized
# key, disables password / passwordless ("none") authentication, restarts
# dropbear, and proves the new key still works.
#
# The private key stays on T14 (`~/.ssh/hermes_mt6000_ed25519`); only the
# public key is committed (`files/mt6000/t14-mt6000-ed25519.pub`).
#
# Env:
#   MT6000_HOST      default 192.0.2.50.1
#   MT6000_KEY       default ~/.ssh/hermes_mt6000_ed25519 (fallback id_ed25519)
#   MT6000_JUMP      optional jump host, e.g. fleet@192.0.2.2.121
#   MT6000_PUBKEY    default files/mt6000/t14-mt6000-ed25519.pub
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
HOST="${MT6000_HOST:-192.0.2.50.1}"
JUMP="${MT6000_JUMP:-}"
KEY="${MT6000_KEY:-$HOME/.ssh/hermes_mt6000_ed25519}"
[ -f "$KEY" ] || KEY="$HOME/.ssh/id_ed25519"
PUBKEY="${MT6000_PUBKEY:-$ROOT/files/mt6000/t14-mt6000-ed25519.pub}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile=/tmp/fleet-known-hosts)
JUMP_ARGS=()
[ -n "$JUMP" ] && JUMP_ARGS=(-J "$JUMP")

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -f "$PUBKEY" ] || die "public key not found: $PUBKEY"
grep -q '^ssh-ed25519 ' "$PUBKEY" || die "$PUBKEY is not an OpenSSH ed25519 public key"
grep -q 't14-mt6000' "$PUBKEY" || die "$PUBKEY is not the T14 MT6000 key"

# Refuse to lock down with a private key that does not match the public key,
# otherwise the proof login afterwards would fail.
key_fp="$(ssh-keygen -yf "$KEY" 2>/dev/null | ssh-keygen -lf - 2>/dev/null | awk '{print $2}')"
pub_fp="$(ssh-keygen -lf "$PUBKEY" 2>/dev/null | awk '{print $2}')"
[ -n "$key_fp" ] && [ "$key_fp" = "$pub_fp" ] \
  || die "$KEY does not match $PUBKEY (refusing to remove the key you are using)"

say "installing the T14 key as the only authorized key"
ssh "${SSH_OPTS[@]}" "${JUMP_ARGS[@]}" -i "$KEY" "root@$HOST" '
set -e
umask 077
cat > /etc/dropbear/authorized_keys
cp /etc/dropbear/authorized_keys /root/.ssh/authorized_keys
chmod 600 /etc/dropbear/authorized_keys /root/.ssh/authorized_keys
uci set dropbear.main.PasswordAuth="off"
uci set dropbear.main.RootPasswordAuth="off"
uci set dropbear.main.enable="1"
uci commit dropbear
/etc/init.d/dropbear restart >/dev/null 2>&1
sleep 2
echo "authorized keys: $(wc -l < /etc/dropbear/authorized_keys)"
echo "PasswordAuth=$(uci -q get dropbear.main.PasswordAuth) RootPasswordAuth=$(uci -q get dropbear.main.RootPasswordAuth)"
'<"$PUBKEY"

say "proving the T14 key still logs in"
ssh "${SSH_OPTS[@]}" "${JUMP_ARGS[@]}" -i "$KEY" "root@$HOST" 'echo LOGIN_OK as $(id -un)' \
  || die "the T14 key cannot log in after lockdown — restore serial access"

say "done — only the T14 key can open an SSH session; passwords are disabled"
