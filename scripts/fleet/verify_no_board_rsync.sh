#!/usr/bin/env bash
# verify_no_board_rsync.sh — evidence predicate for D-121 P2 / ADR-013.
#
# Asserts that NO kanban.db file is being replicated between fleet nodes:
#   * no enabled/installed kanban-*-sync unit on this host (user or system scope)
#   * no crontab (user or root) mentioning a kanban board file copy
#   * no running rsync/scp/ssh-copy process whose args mention kanban.db
#
# Usage: verify_no_board_rsync.sh [host]     # default: this host
# Exit: 0 clean, 1 evidence of board-file replication found.
set -uo pipefail
HOST="${1:-}"
SSH=""
if [ -n "$HOST" ] && [ "$HOST" != "$(hostname)" ] && [ "$HOST" != "localhost" ]; then
  SSH="ssh -o BatchMode=yes -o ConnectTimeout=8 $HOST"
fi
run() { if [ -n "$SSH" ]; then $SSH "$1"; else bash -c "$1"; fi; }

fails=0
note() { printf '%s\n' "$*"; }
bad()  { printf 'FAIL %s\n' "$*"; fails=$((fails+1)); }

note "== board-rsync audit on ${HOST:-$(hostname)} =="

# 1. legacy unit files still present / enabled. NB: kanban-git-sync is the
#    ADR-013 replacement (git-backed shared kanban) and is EXPECTED to be
#    enabled — only the legacy DB-copy units are a failure.
units=$(run "ls ~/.config/systemd/user/kanban-*-sync.{service,timer} 2>/dev/null | grep -v git-sync; \
  systemctl --user list-unit-files 'kanban-*-sync.*' --no-legend 2>/dev/null | grep -v git-sync || true")
if [ -n "$units" ]; then
  enabled=$(run "systemctl --user list-unit-files 'kanban-*-sync.timer' --no-legend 2>/dev/null | grep -v git-sync | awk '\$2!=\"disabled\"{print \$1\": \"\$2}' || true")
  if [ -n "$enabled" ]; then bad "kanban-rsync unit still installed AND enabled: $enabled"; else
    bad "legacy kanban-rsync unit FILES still on disk (retirement incomplete): $(echo "$units" | tr '\n' ' ')"
  fi
else
  note "ok  no legacy kanban-*-sync unit files (kanban-git-sync excluded)"
fi

# 2. crontabs
cron=$(run "crontab -l 2>/dev/null | grep -Ei 'rsync|scp|cp' | grep -iE 'kanban' || true")
[ -z "$cron" ] && note "ok  user crontab has no kanban board copy" || bad "user crontab copies a board: $cron"
rcron=$(run "sudo -n crontab -l 2>/dev/null | grep -Ei 'rsync|scp|cp' | grep -iE 'kanban' || true")
[ -z "$rcron" ] && note "ok  root crontab has no kanban board copy" || bad "root crontab copies a board: $rcron"

# 3. in-flight replication processes — match on the real binary (comm), not on
#    any shell whose command line happens to quote the word rsync (this audit
#    script itself did that: a self-match, observed 2026-10-11).
procs=$(run "ps -eo comm=,args= 2>/dev/null | awk '\$1 ~ /^(rsync|scp|sftp)\$/ {print}' | grep -i 'kanban' || true")
[ -z "$procs" ] && note "ok  no in-flight kanban board replication" || bad "in-flight replication: $procs"

# 4. any kanban.db outside a node-local board dir being served/synced?
note "== end =="
if [ "$fails" -eq 0 ]; then note "RESULT: clean — no kanban.db replication"; exit 0; fi
note "RESULT: $fails problem(s)"; exit 1
