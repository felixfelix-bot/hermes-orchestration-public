#!/bin/sh
# netbird-key-repair.sh — repair the NetBird apt keyring so python-apt works.
#
# Role 01-node-hardening historically wrote the ASCII-armored NetBird public key
# to /usr/share/keyrings/netbird-archive-keyring.gpg. `apt-get update` only warns
# about an unsupported keyring filetype, but python-apt (the Ansible `apt`
# module) fails hard with "Failed to update apt cache after N retries", blocking
# any hardening/converge run. This dearmors the key to a binary keyring and drops
# duplicate deb822/.list source entries.
#
# Usage (needs root):  sudo ./netbird-key-repair.sh
# Or fleet-wide:       ansible -i inventory.ini <hosts> -b -m script -a netbird-key-repair.sh
set -u

kr=/usr/share/keyrings/netbird-archive-keyring.gpg

# Only act if a NetBird apt source is present.
if ls /etc/apt/sources.list.d/netbird.* >/dev/null 2>&1; then
  if ! file -b "$kr" 2>/dev/null | grep -q "OpenPGP"; then
    curl -fsSL https://pkgs.netbird.io/debian/public.key \
      | gpg --dearmor --yes -o "$kr" && chmod 0644 "$kr"
  fi
fi

# De-duplicate sources: keep the deb822 .sources, drop the legacy .list.
[ -f /etc/apt/sources.list.d/netbird.sources ] \
  && rm -f /etc/apt/sources.list.d/netbird.list
[ -f /etc/apt/sources.list.d/nodesource.sources ] \
  && rm -f /etc/apt/sources.list.d/nodesource.list

apt-get update >/dev/null 2>&1
rc=$?
printf 'host=%s keyring=%s apt_rc=%s\n' \
  "$(hostname)" "$(file -b "$kr" 2>/dev/null | cut -d, -f1)" "$rc"
exit "$rc"
