#!/usr/bin/env bash
# scripts/fleet/ssh-keys-only.sh — idempotent keys-only SSH drop-in.
#
# Fleet nodes and egress-only peers get this posture from roles 01-node-hardening
# and 03-fips-mesh respectively (config-as-code). This standalone script is the
# break-glass / one-off equivalent: enforce keys-only by hand on any node.
#
# MUST be named 00-* : sshd uses the FIRST value it obtains for each keyword and
# sshd_config.d drop-ins load in lexical order, so an earlier drop-in (e.g.
# cloud-init's 50-cloud-init.conf) would otherwise shadow the policy.
#
# Run as root:  sudo bash ssh-keys-only.sh
set -euo pipefail

export PATH="/usr/sbin:/sbin:$PATH"
SSHD="$(command -v sshd || echo /usr/sbin/sshd)"
dropin=/etc/ssh/sshd_config.d/00-hermes-keys-only.conf
install -d -m 0755 /etc/ssh/sshd_config.d
umask 022

cat > "$dropin" <<'CONF'
# Managed by hermes-orchestration (keys-only). MUST sort first in sshd_config.d:
# sshd uses the FIRST value it sees, so an earlier drop-in would otherwise win.
PasswordAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
AuthenticationMethods publickey
CONF
chmod 0644 "$dropin"

rm -f /etc/ssh/sshd_config.d/50-cloud-init.conf \
      /etc/ssh/sshd_config.d/00-shc-root-login.conf \
      /etc/ssh/sshd_config.d/99-hermes-hardening.conf

$SSHD -t
systemctl reload ssh 2>/dev/null || systemctl reload sshd

echo "keys-only applied:"
$SSHD -T 2>/dev/null | grep -Ei '^(passwordauthentication|permitrootlogin|pubkeyauthentication|kbdinteractiveauthentication|challengeresponseauthentication|authenticationmethods) '
