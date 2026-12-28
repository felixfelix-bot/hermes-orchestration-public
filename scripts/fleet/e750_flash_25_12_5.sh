#!/usr/bin/env bash
# e750_flash_25_12_5.sh — flash the verified GL-E750 25.12.5 sysupgrade.
#
# The image is downloaded/verified on the operator host, streamed over SSH
# (the image has no sftp-server), and installed with `sysupgrade -n`. The
# U-Boot environment backup is preserved; `fw_env.config` is restored after
# boot because 25.12.5 ships without it.
#
# Env:
#   E750_HOST              pre-flash address (default 192.0.2.8.1)
#   E750_POST_HOST         fresh-config address (default 192.0.2.1.1)
#   E750_SSH_KEY           key (defaults to TOLLGATE_SSH_KEY)
#   E750_SSH_PASSWORD      password (sshpass) if no key
#   E750_JUMP              optional ProxyJump host
#   E750_KNOWN_HOSTS       default /tmp/e750-known-hosts
#   E750_WORKDIR           default $HOME
#   E750_IMAGE_URL         default downloads.openwrt.org 25.12.5
#   E750_IMAGE_SHA256      default 78d24f6d...
#   E750_WAIT_SECS         default 240
#   E750_NO_FLASH=1        download/verify/preflight only
set -euo pipefail

HOST="${E750_HOST:-192.0.2.8.1}"
POST_HOST="${E750_POST_HOST:-192.0.2.1.1}"
KEY="${E750_SSH_KEY:-${TOLLGATE_SSH_KEY:-}}"
PASSWORD="${E750_SSH_PASSWORD:-}"
JUMP="${E750_JUMP:-}"
KNOWN="${E750_KNOWN_HOSTS:-/tmp/e750-known-hosts}"
WORKDIR="${E750_WORKDIR:-$HOME}"
URL="${E750_IMAGE_URL:-https://downloads.openwrt.org/releases/25.12.5/targets/ath79/nand/openwrt-25.12.5-ath79-nand-glinet_gl-e750-squashfs-sysupgrade.bin}"
SHA="${E750_IMAGE_SHA256:-78d24f6da5da1785d57cdfe7e98976cd53651d61e5d460919e6219a9e4ae3a16}"
WAIT="${E750_WAIT_SECS:-240}"
NO_FLASH="${E750_NO_FLASH:-0}"

say() { printf '==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new
          -o UserKnownHostsFile="$KNOWN")
KEY_ARGS=()
[ -n "$KEY" ] && KEY_ARGS=(-i "$KEY")
JUMP_ARGS=()
[ -n "$JUMP" ] && JUMP_ARGS=(-J "$JUMP")

_ssh_cmd() {
  local host="$1"
  if [ -n "$PASSWORD" ] && [ -z "$KEY" ]; then
    local sp
    sp="$(command -v sshpass || true)"
    [ -n "$sp" ] || die "E750_SSH_PASSWORD requires sshpass"
    printf '%s\0' "$sp" -p "$PASSWORD" ssh "${SSH_OPTS[@]}" "${JUMP_ARGS[@]}" \
      -o BatchMode=no "root@$host"
  else
    printf '%s\0' ssh "${SSH_OPTS[@]}" "${JUMP_ARGS[@]}" "${KEY_ARGS[@]}" "root@$host"
  fi
}
rsh() { mapfile -d '' -t _cmd < <(_ssh_cmd "$HOST"); "${_cmd[@]}" "$@"; }
rsh_post() { mapfile -d '' -t _cmd < <(_ssh_cmd "$POST_HOST"); "${_cmd[@]}" "$@"; }

mkdir -p "$WORKDIR"
IMG="$WORKDIR/e750-25.12.5-sysupgrade.bin"
if [ ! -f "$IMG" ]; then
  say "downloading 25.12.5 image"
  curl -fsSL -m 120 -o "$IMG.tmp" "$URL"
  mv "$IMG.tmp" "$IMG"
fi
say "verifying image"
echo "$SHA  $IMG" | sha256sum -c -

say "preflight SSH to $HOST"
rsh 'echo OK' >/dev/null || die "cannot SSH to $HOST before flashing"

say "backing up config and U-Boot env on the E750"
rsh 'sysupgrade -b /tmp/e750-config-backup.tar.gz >/dev/null 2>&1 || true; dd if=/dev/mtd1 of=/tmp/e750-mtd1.bin bs=64k 2>/dev/null || true; ls -l /tmp/e750-config-backup.tar.gz /tmp/e750-mtd1.bin 2>/dev/null || true'

say "streaming image to the E750 (no sftp-server)"
cat "$IMG" | rsh 'cat > /tmp/e750-25.12.5.bin'
rsh "sha256sum /tmp/e750-25.12.5.bin" | grep -q "$SHA" || die "image hash mismatch on the E750"
say "image verified on the E750"

if [ "$NO_FLASH" = "1" ]; then
  say "E750_NO_FLASH=1: stopping before sysupgrade"
  exit 0
fi

say "flashing with sysupgrade -n (the SSH connection will drop)"
rsh 'sysupgrade -n /tmp/e750-25.12.5.bin' 2>&1 | tail -5 || true

say "waiting for the fresh system at $POST_HOST (up to ${WAIT}s)"
ok=0
elapsed=0
while [ "$elapsed" -lt "$WAIT" ]; do
  sleep 10
  elapsed=$((elapsed + 10))
  if ping -c1 -W1 "$POST_HOST" >/dev/null 2>&1; then
    if rsh_post 'echo OK' >/dev/null 2>&1; then ok=1; break; fi
  fi
done
[ "$ok" = "1" ] || die "fresh system did not answer at $POST_HOST; use serial U-Boot recovery"

say "restoring fw_env.config and checking bootcmd"
rsh_post 'printf "/dev/mtd1 0x0 0x10000 0x10000\n" > /etc/fw_env.config; fw_printenv bootcmd 2>&1'

say "setting the bench LAN address to 192.0.2.8.1"
rsh_post "uci set network.lan.ipaddr='192.0.2.8.1'; uci set network.lan.netmask='255.255.255.0'; uci commit network; /etc/init.d/network restart >/dev/null 2>&1; echo LAN_SET" || true

say "done — next run e750_mode_a_apply.sh (defaults: hermes-lan / TollGate-E750)"
say "bootcmd must remain: cp.b 0x9f060000 0x81000000 0x400000; bootm 0x81000000"
