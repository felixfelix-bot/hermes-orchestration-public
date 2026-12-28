#!/usr/bin/env bash
# fleet_scheduler_live_reload_readback.sh — make a deployed fleet_scheduler fix
# actually take effect, and read the post-condition back FROM THE NODE.
#
# Why this exists (t_a65c116c, CobradorWave 2026-10-15)
# -----------------------------------------------------
# A code fix that is *deployed* is not a fix that is *running*. On CobradorWave
# the fixed fleet_scheduler.py landed on disk at 2026-10-11 22:16, but the unit
# had been started 2026-10-10 17:53 and `Restart=on-failure` never fired
# (`NRestarts=0` because the process never failed). The old code therefore kept
# executing for another 4 days: unpruned state file, 174 MB RSS, 1.08 GB of
# swap charged, and a cgroup peak pinned at the 1 GiB MemoryHigh.
#
# A service reload is the whole remedy, and AGENTS.md gate 6 requires the
# post-condition to be read back from the node rather than taken from the
# unit's own self-report. This script does both and prints a before/after block.
#
# It does NOT create, remove or lift freeze markers: if an ESTOP /
# .fleet_quarantine / .dispatch_frozen is present the restarted scheduler
# re-reads it and stays frozen, so no dispatch behaviour changes.
#
# Usage (on the target node):
#   ./fleet_scheduler_live_reload_readback.sh [unit] [settle_seconds]
# Defaults: unit=fleet-scheduler.service, settle=170s (>=1 full 120s tick).
set -u

U="${1:-fleet-scheduler.service}"
SETTLE="${2:-170}"
STATE="${HERMES_HOME:-$HOME/.hermes}/bot/fleet_queue_state.json"

snap() {
  local tag="$1" pid
  pid=$(systemctl --user show "$U" -p MainPID --value)
  echo "===== $tag ====="
  echo "host:             $(hostname)"
  echo "ts:               $(date -Is)"
  echo "mainpid:          $pid"
  echo "proc_start:       $(ps -o lstart= -p "$pid" 2>/dev/null || echo '-')"
  systemctl --user show "$U" -p MemoryCurrent -p MemoryPeak -p MemoryHigh \
      -p MemoryMax -p NRestarts -p CPUUsageNSec
  if [ -r "/proc/$pid/status" ]; then
    grep -E '^(VmRSS|VmHWM|VmSwap|Threads)' "/proc/$pid/status" | sed 's/^/  /'
    echo "  read_bytes: $(awk '/^read_bytes/{print $2}' "/proc/$pid/io" 2>/dev/null || echo -)"
  fi
  echo "state_file_bytes: $(stat -c %s "$STATE" 2>/dev/null || echo -)"
  if command -v jq >/dev/null 2>&1; then
    echo "state_counts:     $(jq -c '{tasks:(.tasks|length),
        claims:(.claims|length),
        claim_entries:([.claims[]|length]|add//0)}' "$STATE" 2>/dev/null || echo -)"
  fi
  echo "freeze_markers:   $(for m in "$HOME/.hermes/ESTOP" \
      "$HOME/.hermes/bot/.fleet_quarantine" \
      "$HOME/.hermes/bot/.fleet_offload_disabled" \
      "$HOME/.hermes/bot/.dispatch_frozen"; do
        [ -e "$m" ] && printf '%s ' "$(basename "$m")"; done)"
}

snap "BEFORE (pre-reload)"
echo
echo ">>> systemctl --user restart $U"
systemctl --user restart "$U"
echo "restart_rc=$?"
echo
sleep 20
snap "T+20s"
sleep "$SETTLE"
snap "T+$((SETTLE + 20))s"
echo
echo "===== journal (last 15) ====="
journalctl --user -u "$U" -n 15 --no-pager | tail -15
