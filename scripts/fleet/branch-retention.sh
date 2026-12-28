#!/usr/bin/env bash
# branch-retention.sh — cap the auto-generated `backup/<host>/dirty-<ts>`
# branches minted by repo_drift_check.py's quarantine loop.
#
# Root cause it addresses: repo_drift_check.timer runs every 30 min and, for a
# perpetually-dirty runtime checkout, creates a backup branch each tick with no
# retention (measured 2026-10-05: 155 branches in hermes-bot). Those branches
# are snapshots — the same state is also written to the quarantine dir as
# patch + untracked tar. This keeps the N most recent and deletes older ones.
#
# The real fix (done for ~/.hermes/bot) is to remove the dirtiness at source.
#
# Usage: branch-retention.sh [--repo PATH] [--pattern GLOB] [--keep N] [--apply]
#   default: pattern 'backup/*/dirty-*', keep 5, dry-run
set -uo pipefail
export LC_ALL=C LANG=C

REPO="$HOME/hermes-orchestration"
PATTERN='backup/*/dirty-*'
KEEP=5
APPLY=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --pattern) PATTERN="$2"; shift 2 ;;
    --keep) KEEP="$2"; shift 2 ;;
    --apply) APPLY=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

cd "$REPO" || exit 1
mapfile -t branches < <(git for-each-ref --sort=-committerdate --format='%(refname:short)' "refs/heads/$PATTERN")
total=${#branches[@]}
echo "branch-retention: repo=$REPO pattern=$PATTERN total=$total keep=$KEEP apply=$APPLY"
if [ "$total" -le "$KEEP" ]; then echo "nothing to prune"; exit 0; fi

i=0
for b in "${branches[@]}"; do
  i=$((i+1))
  [ "$i" -le "$KEEP" ] && { echo "  keep    $b"; continue; }
  if [ "$APPLY" = "1" ]; then
    git branch -D "$b" >/dev/null 2>&1 && echo "  deleted $b"
  else
    echo "  WOULD delete $b"
  fi
done
git reflog expire --expire=now --all >/dev/null 2>&1 || true
git gc --prune=now --quiet >/dev/null 2>&1 || true
