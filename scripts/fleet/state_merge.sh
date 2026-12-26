#!/usr/bin/env bash
# state_merge.sh — merge each origin/state/<node> branch into master (MANAGER only).
#
# Producers (each node's state worktree) push linear `state/<node>` commits. This
# job merges them to master from a dedicated merge worktree, so the primary clone
# is never a committer. Conflict => abort + loud exit (the cron alerts).
#
# Usage: state_merge.sh          # merge all origin/state/* and push master
set -euo pipefail
PRIMARY="${HERMES_ORCHESTRATION_REPO:-$HOME/hermes-orchestration}"
WT="${STATE_MERGE_WORKTREE:-$HOME/worktrees/ho-merge}"
cd "$PRIMARY"; git fetch origin --quiet

# Capture the list before grepping: under `set -o pipefail`, piping
# `git worktree list` straight into `grep -q` fails spuriously — grep exits
# on first match, git gets SIGPIPE (141), and pipefail surfaces that as a
# failed pipeline, so an already-registered worktree looks absent and the
# `git worktree add` below dies with "already exists".
if ! grep -qxF "worktree $WT" <<<"$(git worktree list --porcelain)"; then
  git worktree add --detach --force "$WT" origin/master >/dev/null 2>&1
fi
cd "$WT"
git fetch origin --quiet
# The primary clone holds `master` (it is the deploy mirror), and git forbids
# the same branch checked out in two worktrees. Merge on a detached HEAD at
# origin/master and publish with an explicit HEAD:master refspec.
git checkout --detach --force origin/master >/dev/null 2>&1
git reset --hard origin/master >/dev/null

merged=0
for ref in $(git for-each-ref --format='%(refname:short)' refs/remotes/origin/state/); do
  node="${ref#origin/state/}"
  if git merge-base --is-ancestor "$ref" HEAD; then
    echo "state/$node: already merged"; continue
  fi
  if git merge --no-edit --no-ff "$ref" >/dev/null 2>&1; then
    echo "state/$node: merged"; merged=1
  else
    git merge --abort 2>/dev/null || true
    echo "state/$node: MERGE CONFLICT — resolve by regenerating state and retrying" >&2
    exit 1
  fi
done

if [ "$merged" = 1 ]; then
  git push origin HEAD:master
  echo "master updated"
else
  echo "nothing to merge"
fi
