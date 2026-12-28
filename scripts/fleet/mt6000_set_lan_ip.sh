#!/usr/bin/env bash
# Change the MT6000 LAN to a non-overlapping /24 and keep a UCI backup.
# This is intentionally a separate, explicit action because restarting network
# drops the SSH session. Run it only with a console/rescue path available.
set -euo pipefail

HOST="${MT6000_HOST:-192.0.2.1.1}"
KEY="${MT6000_SSH_KEY:-$HOME/.ssh/id_ed25519}"
NEW_IP="${MT6000_LAN_IP:-192.0.2.50.1}"
NETMASK="${MT6000_LAN_NETMASK:-255.255.255.0}"
SSH_OPTS=(-o BatchMode=yes -o IdentitiesOnly=yes -i "$KEY" -o ConnectTimeout=10
          -o StrictHostKeyChecking=accept-new)

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[ -f "$KEY" ] || die "SSH key not found: $KEY"
say "Checking MT6000 SSH access at $HOST"
ssh "${SSH_OPTS[@]}" root@"$HOST" true 2>/dev/null ||
  die "Cannot SSH to root@$HOST with $KEY. Add the controller key to the router first."

old_ip="$(ssh "${SSH_OPTS[@]}" root@"$HOST" 'uci get network.lan.ipaddr 2>/dev/null || true')"
say "Current LAN IP: ${old_ip:-unknown}"
if [ "$old_ip" = "$NEW_IP" ]; then
  say "MT6000 LAN is already $NEW_IP"
  exit 0
fi

backup="/root/network.before-lan-reip.$(date +%Y%m%dT%H%M%S).uci"
say "Backing up network config to $backup"
ssh "${SSH_OPTS[@]}" root@"$HOST" "uci export network > '$backup'; chmod 600 '$backup'"

say "Setting LAN to $NEW_IP/$NETMASK and scheduling network restart"
ssh "${SSH_OPTS[@]}" root@"$HOST" "
  set -e
  uci set network.lan.proto='static'
  uci set network.lan.ipaddr='$NEW_IP'
  uci set network.lan.netmask='$NETMASK'
  uci commit network
  nohup sh -c 'sleep 3; /etc/init.d/network restart' >/root/mt6000-lan-restart.log 2>&1 &
  echo scheduled
"

cat <<EOF

LAN change scheduled on the MT6000.

  old: ${old_ip:-unknown}
  new: $NEW_IP/$NETMASK
  backup: $backup
  restart log: /root/mt6000-lan-restart.log

The SSH session will drop. Reconnect at:

  ssh -i $KEY root@$NEW_IP

If the new address does not answer, use the console and restore the backup
with: uci import network < "$backup" && uci commit network && reboot
EOF
