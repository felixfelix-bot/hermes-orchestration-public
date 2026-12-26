#!/usr/bin/env bash
# reaper-consolidation-audit.sh — read-only evidence for the consolidation gate
# ---------------------------------------------------------------------------
# For every candidate unit in a reaper plan (DELETE and needs-decision alike),
# print the facts that decided it: path, planned verdict, reason, du size, age,
# and the raw git state behind the consolidation HARD GATE (Felix 2026-09-13):
#   dirty   = uncommitted change outside the build trees    (must be 0)
#   unpushed= commits in HEAD not reachable from any remote (must be 0)
#   onremote= number of remote branches containing HEAD      (must be > 0)
#
# Usage: bash reaper-consolidation-audit.sh <plan.tsv> [out.txt]
# Reads only. Never deletes anything.
set -uo pipefail

PLAN="${1:?usage: reaper-consolidation-audit.sh <plan.tsv> [out.txt]}"
OUT="${2:-/dev/stdout}"

{
  printf '== reaper consolidation audit %s ==\n' "$(date -Is)"
  printf 'plan: %s\n' "$PLAN"
  printf '%-8s %8s %5s %-70s %s\n' VERDICT SIZE_MB AGE_D UNIT GIT_STATE
  awk -F'\t' '$1=="DELETE" || $5 ~ /^needs-decision/ || $5 ~ /^live-build-proc/ {print $1"\t"$2"\t"$3"\t"$4"\t"$5}' "$PLAN" |
  while IFS=$'\t' read -r verdict mb mt path reason; do
    unit="$(dirname "$path")"
    [ -d "$unit" ] || { printf '%-8s %8s %5s %-70s GONE\n' "$verdict" "$mb" "-" "$unit"; continue; }
    age=$(( ( $(date +%s) - mt ) / 86400 ))
    if git -C "$unit" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      dirty=$(git -C "$unit" status --porcelain 2>/dev/null |
              awk -v t="$(basename "$path")" '{p=$0; sub(/^.../,"",p); split(p,a,"/"); if (a[1]!=t) n++} END{print n+0}')
      unpushed=$(git -C "$unit" rev-list --count HEAD --not --remotes 2>/dev/null || echo '?')
      onremote=$(git -C "$unit" branch -r --contains HEAD 2>/dev/null | grep -c . || true)
      state="dirty=$dirty unpushed=$unpushed onremote=$onremote"
    else
      state="not-a-git-repo -> needs-decision"
    fi
    printf '%-8s %8s %5s %-70s %s\n' "$verdict" "$mb" "$age" "$unit" "$state"
    printf '         reason: %s\n' "$reason"
  done
} >"$OUT"
[ "$OUT" = "/dev/stdout" ] || printf 'written: %s\n' "$OUT"
