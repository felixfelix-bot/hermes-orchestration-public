#!/usr/bin/env bash
# reaper-audit.sh — post-hoc audit of a reaper plan (or of the paths it deleted)
# ---------------------------------------------------------------------------
# For every DELETE line in a plan TSV (as produced by
# worktree-build-artifact-reaper.sh --plan FILE), print the du size, the
# directory mtime, and - critically - every kanban card whose workspace_path is
# that directory or an ancestor of it, with its status.  This is the evidence
# that a reaped tree belonged to a dormant/no card and not to a live task.
#
# Usage: bash reaper-audit.sh <plan.tsv> [report-file]
# Exit: 0 always (audit only); prints the report to stdout.
set -uo pipefail
PLAN="${1:?usage: reaper-audit.sh <plan.tsv> [report]}"
OUT="${2:-/dev/stdout}"
KANBAN="${REAPER_KANBAN_HOME:-$HOME/.hermes/kanban}"

{
  printf '== reaper plan audit  %s ==\n' "$(date -Is)"
  printf 'plan: %s\n' "$PLAN"
  printf 'kanban root: %s\n' "$KANBAN"
  while IFS=$'\t' read -r verdict mb mtime path reason; do
    [ "$verdict" = "DELETE" ] || continue
    printf -- '--- %s (%sM, %s)\n' "$path" "$mb" "$reason"
    du -sm -- "$path" 2>&1 | sed 's/^/    du /'
    stat -c '    dir_mtime %y' "$path" 2>&1
    cards=0
    for db in "$KANBAN/kanban.db" "$KANBAN"/boards/*/kanban.db; do
      [ -f "$db" ] || continue
      rows=$(sqlite3 "file:$db?mode=ro" \
        "select id||' '||status||' '||coalesce(workspace_kind,'')||' :: '||coalesce(workspace_path,'') from tasks where workspace_path is not null and workspace_path<>'' and (workspace_path='$path' or '$path' like workspace_path||'/%')" 2>/dev/null)
      if [ -n "$rows" ]; then
        while IFS= read -r line; do
          printf '    card(%s) %s\n' "$(basename "$(dirname "$db")")" "$line"
          cards=$((cards+1))
        done <<<"$rows"
      fi
    done
    [ "$cards" = 0 ] && printf '    card_reference NONE (orphan: no card claims this path or an ancestor)\n'
    printf '    open_fds %s\n' "$(lsof -w +D "$path" 2>/dev/null | grep -v '^COMMAND' | grep -c .)"
    live=$(pgrep -fc -- "$path" 2>/dev/null); printf '    live_procs %s\n' "${live:-0}"
  done <"$PLAN"
  printf '== audit end %s ==\n' "$(date -Is)"
} >"$OUT" 2>&1

if [ "$OUT" != "/dev/stdout" ]; then cat "$OUT"; fi
exit 0
