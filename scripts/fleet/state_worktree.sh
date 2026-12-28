#!/usr/bin/env bash
# state_worktree.sh — create/refresh the dedicated state-sync worktree.
#
# state-sync used to commit in the PRIMARY clone (on master), colliding with
# agents and diverging history. It now commits in this worktree on branch
# `state/<node>`; the manager merges state/<node> -> master (I3) and the primary
# is kept a clean mirror (I4).
#
# Usage: state_worktree.sh [node]   (default node: $FLEET_NODE or hostname -s)
set -euo pipefail
PRIMARY="${HERMES_ORCHESTRATION_REPO:-$HOME/hermes-orchestration}"
NODE="${1:-${FLEET_NODE:-$(hostname -s)}}"
WT="${STATE_WORKTREE:-$HOME/worktrees/ho-state}"
BR="state/$NODE"
cd "$PRIMARY"
git fetch origin --quiet
if git worktree list --porcelain | grep -q "worktree $WT$"; then
  cd "$WT"; git checkout -B "$BR" >/dev/null 2>&1 || true
else
  git worktree add -B "$BR" "$WT" origin/master
fi
echo "state worktree ready: $WT on $BR"
