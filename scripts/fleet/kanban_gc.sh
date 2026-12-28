#!/usr/bin/env bash
# kanban_gc.sh — bounded loose-object gc for the git-backed kanban (ADR-013).
#
# The 5-minute kanban sync (`kanban_git.py sync`, `git add -A` over the whole
# board tree) mints thousands of loose git objects per commit. The repo sets
# gc.auto=0 so gc is explicit (git's implicit auto-gc raced the sync and, once
# a filesystem ran out of inodes, could no longer create pack temp files). Left
# unchecked, loose objects grow unbounded until they exhaust the filesystem's
# inode table (node-e 2026-10-06: ~9.8M objects filled a 9.83M-inode ext4).
#
# Usage: kanban_gc.sh [--repo PATH] [--threshold N] [--if-needed]
#   --if-needed : only gc when loose objects >= --threshold (default 200000)
set -euo pipefail

REPO="${KANBAN_REPO:-$HOME/hermes-kanban}"
THRESHOLD="${KANBAN_GC_THRESHOLD:-200000}"
IF_NEEDED=0
while [ $# -gt 0 ]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --threshold) THRESHOLD="$2"; shift 2 ;;
    --if-needed) IF_NEEDED=1; shift ;;
    *) echo "kanban_gc: unknown arg $1" >&2; exit 2 ;;
  esac
done

if [ ! -d "$REPO/.git" ]; then
  echo "kanban_gc: $REPO is not a git repo — nothing to do"
  exit 0
fi

loose=$(git -C "$REPO" count-objects -v 2>/dev/null | awk '/^count:/{print $2}')
loose=${loose:-0}
if [ "$IF_NEEDED" = "1" ] && [ "$loose" -lt "$THRESHOLD" ]; then
  echo "kanban_gc: loose=$loose < $THRESHOLD — skip"
  exit 0
fi

echo "kanban_gc: packing $loose loose object(s) in $REPO"
git -C "$REPO" gc --prune=now
after=$(git -C "$REPO" count-objects -v 2>/dev/null | awk '/^count:/{print $2}')
echo "kanban_gc: loose ${loose} -> ${after:-?}"
