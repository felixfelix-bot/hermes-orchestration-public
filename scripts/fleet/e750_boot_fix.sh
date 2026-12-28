#!/usr/bin/env bash
# e750_boot_fix.sh — repair the E750 U-Boot bootcmd from the running OS.
#
# The factory U-Boot environment was erased, so U-Boot used its built-in
# GL-MIFI default (`nboot` from NAND) and failed with `Bad Magic Number 0x55424923`.
# The kernel is on SPI NOR at 0x9f060000; this script backs up the env partition,
# writes the correct bootcmd, verifies the readback, reboots, and waits for SSH.
#
# Env:
#   E750_HOST          default 192.0.2.1.1 (recovery LAN) or 192.0.2.8.1
#   E750_SSH_KEY       optional private key
#   E750_KNOWN_HOSTS   default /tmp/e750-known-hosts
#   E750_ENV_BACKUP    default ~/e750-mtd1-backup.bin
#   E750_NO_REBOOT=1   write/verify only, do not reboot
set -euo pipefail

HOST="${E750_HOST:-192.0.2.1.1}"
KEY="${E750_SSH_KEY:-}"
KNOWN="${E750_KNOWN_HOSTS:-/tmp/e750-known-hosts}"
BACKUP="${E750_ENV_BACKUP:-$HOME/e750-mtd1-backup.bin}"

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile="$KNOWN")
KEY_ARGS=()
[ -n "$KEY" ] && KEY_ARGS=(-i "$KEY")

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
rsh() { ssh "${SSH_OPTS[@]}" "${KEY_ARGS[@]}" "root@$HOST" "$@"; }

say "checking SSH to $HOST"
rsh 'echo OK' >/dev/null || die "cannot SSH to $HOST"

say "backing up /dev/mtd1 to $BACKUP"
rsh 'dd if=/dev/mtd1 of=/tmp/mtd1.bak bs=64k count=1 2>/dev/null; wc -c < /tmp/mtd1.bak' >/dev/null
rsh 'cat /tmp/mtd1.bak' >"$BACKUP"
[ "$(wc -c <"$BACKUP")" -eq 65536 ] || die "backup is not 64 KB"
sha256sum "$BACKUP"

say "writing /etc/fw_env.config"
rsh 'printf "/dev/mtd1 0x0 0x10000 0x10000\n" > /etc/fw_env.config; cat /etc/fw_env.config'

say "writing the boot environment"
rsh 'sh -s' <<'EOS'
set -e
fw_setenv bootcmd 'cp.b 0x9f060000 0x81000000 0x400000; bootm 0x81000000'
fw_setenv bootdelay 2
fw_setenv baudrate 115200
fw_setenv ipaddr 192.0.2.1.1
fw_setenv serverip 192.0.2.1.2
fw_setenv firmware_addr 0x9f060000
fw_setenv firmware_name openwrt-25.12.5-ath79-nand-glinet_gl-e750-squashfs-sysupgrade.bin
for v in bootcmd bootdelay baudrate ipaddr serverip firmware_addr firmware_name; do
  fw_printenv "$v"
done
EOS

if [ "${E750_NO_REBOOT:-0}" = "1" ]; then
  say "E750_NO_REBOOT=1 — skipping reboot"
  exit 0
fi

say "rebooting and waiting for SSH"
rsh 'sync; reboot' >/dev/null 2>&1 || true

up=0
for _ in $(seq 1 60); do
  if rsh 'echo up' >/dev/null 2>&1; then up=1; break; fi
  sleep 3
done
[ "$up" = 1 ] || die "E750 did not come back within 180 s — use serial/U-Boot"

say "verifying the unattended boot"
rsh 'echo "uptime=$(cut -d. -f1 /proc/uptime)s"; fw_printenv bootcmd; cat /proc/cmdline; echo "eth0_carrier=$(cat /sys/class/net/eth0/carrier)"'
