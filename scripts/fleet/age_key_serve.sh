#!/usr/bin/env bash
# age_key_serve.sh — server-side forced SSH command for transient age-key fetch.
#
# Bind this in the fetcher's authorized_keys entry so the key can ONLY read the
# age key, e.g. on the local authority node (operator machine):
#
#   command="$HOME/.hermes/scripts/age_key_serve.sh",no-pty,no-port-forwarding,\
#   no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA... node-c@fleet
#
# The requested command is ignored by sshd when command= is set; output is the
# assembled age key (nothing is written on the caller).
set -euo pipefail
key="${HOME}/.hermes/keys/fleet-age.key"
if [ ! -r "$key" ]; then
  echo "age_key_serve: age key not readable" >&2
  exit 1
fi
# Emit only the secret line (SOPS_AGE_KEY wants the raw key, not comments).
grep -h '^AGE-SECRET-KEY-1' "$key"
