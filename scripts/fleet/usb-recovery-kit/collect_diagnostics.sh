#!/usr/bin/env bash
# Read-only console diagnostics for Hermes fleet laptop recovery.
# Saves all output to a timestamped log on the USB/SSK data partition.
set -u -o pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
LOG_DIR="${1:-$SCRIPT_DIR/../recovery-logs}"

umask 022
if ! mkdir -p "$LOG_DIR"; then
  echo "collect_diagnostics: cannot create log dir: $LOG_DIR" >&2
  exit 2
fi
LOG_DIR="$(cd -- "$LOG_DIR" && pwd -P)"

HOST="$(hostname -s 2>/dev/null || hostname || echo unknown)"
HOST="${HOST//[^A-Za-z0-9_.-]/_}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
LOG_FILE="$(mktemp "$LOG_DIR/hermes-diagnose-${HOST}-${STAMP}-XXXXXX.log")" || {
  echo "collect_diagnostics: cannot create log file in $LOG_DIR" >&2
  exit 2
}

run() {
  {
    printf '\n== $ '
    printf '%q ' "$@"
    printf '==\n'
  } >> "$LOG_FILE"
  # Keep each command bounded; diagnostics must never hang the console session.
  timeout 25 "$@" >> "$LOG_FILE" 2>&1
  local rc=$?
  printf '[exit %s]\n' "$rc" >> "$LOG_FILE"
}

{
  echo "Hermes fleet diagnostic log"
  echo "started_utc: $(date -u -Is 2>/dev/null || date)"
  echo "hostname: $(hostname -f 2>/dev/null || hostname)"
  echo "invoking_user: ${SUDO_USER:-$(id -un 2>/dev/null || echo unknown)}"
  echo "kit_dir: $SCRIPT_DIR"
  echo "log_dir: $LOG_DIR"
} > "$LOG_FILE"

run hostname -f
run date -Is
run uname -a
run cat /etc/os-release
run uptime
run id

run systemctl is-active fips systemd-networkd NetworkManager ssh ssh.socket
run systemctl show -p Id,LoadState,ActiveState,SubState,UnitFileState \
  fips.service systemd-networkd.service NetworkManager.service ssh.service ssh.socket
run systemctl list-units --failed --no-legend --plain --no-pager

run ip -br link
run ip -br addr
run ip route
run ip -6 route
run ip -6 neigh
run networkctl status --no-pager
run networkctl list
run nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device
run nmcli -t -f NAME,TYPE,DEVICE connection show

run fipsctl show self
run fipsctl show peers
run ss -ltnp

run df -h
run df -i

{
  echo
  echo "finished_utc: $(date -u -Is 2>/dev/null || date)"
  echo "log_file: $LOG_FILE"
} >> "$LOG_FILE"

if [ -n "${SUDO_USER:-}" ] && id "$SUDO_USER" >/dev/null 2>&1; then
  chown "$SUDO_USER":"$(id -gn "$SUDO_USER")" "$LOG_FILE" 2>/dev/null || true
fi
chmod 0600 "$LOG_FILE" 2>/dev/null || true

printf 'diagnostic log saved: %s\n' "$LOG_FILE"
