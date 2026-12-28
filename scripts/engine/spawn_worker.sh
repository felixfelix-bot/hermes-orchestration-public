#!/usr/bin/env bash
# spawn_worker — create a new worktree + reconcile a worker profile for it.
# Usage: spawn_worker.sh <repo> <branch> [worktree-path]
# Then run worktree_sync to register the profile (idempotent).
#
# The worktree ALWAYS starts from an explicit base (default origin/master) —
# NEVER from the repo's current HEAD. Incident 2026-10-09: two PRs (#434, #435)
# were cut from worktrees with no start point, so they silently branched off
# whatever the primary clone happened to have checked out (open PR #431) and
# each carried that PR's foreign commits into their own diffs. An explicit,
# fetched base makes that class of leak impossible.
set -euo pipefail
repo="${1:?usage: spawn_worker.sh <repo> <branch> [path]}"
branch="${2:?usage: spawn_worker.sh <repo> <branch> [path]}"
wt="${3:-$HOME/$(basename "$repo")-$(echo "$branch" | tr -c 'a-zA-Z0-9' '-' | sed 's/--*/-/g; s/^-//; s/-$//')}"

base="${BASE_REF:-origin/master}"

if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch" 2>/dev/null; then
    # Branch already exists locally — reuse it, unchanged behaviour.
    if ! git -C "$repo" worktree add "$wt" "$branch"; then
        echo "spawn_worker: ERROR: failed to create worktree $wt for existing branch $branch" >&2
        exit 1
    fi
    base_desc="$branch (existing branch)"
else
    # New branch — must start from an explicit, freshly-fetched base.
    git -C "$repo" fetch origin master --quiet 2>/dev/null || true
    resolved="$(git -C "$repo" rev-parse --symbolic-full-name --quiet "$base" 2>/dev/null || true)"
    if [ -z "$base" ] || [ "$base" = "HEAD" ] || [ -z "$resolved" ]; then
        echo "spawn_worker: WARNING: base ref '$base' resolves to HEAD (or nothing) — the new branch" >&2
        echo "spawn_worker: WARNING: will carry whatever is currently checked out in $repo," >&2
        echo "spawn_worker: WARNING: possibly another open PR's commits. Set BASE_REF=origin/master." >&2
    fi
    if ! git -C "$repo" worktree add -b "$branch" "$wt" "$base"; then
        echo "spawn_worker: ERROR: failed to create worktree $wt branching $branch from '$base'." >&2
        echo "spawn_worker: ERROR: refusing to fall back to HEAD (that is how foreign commits leak into PRs)." >&2
        exit 1
    fi
    base_desc="$base @ $(git -C "$wt" rev-parse --short HEAD)"
fi

echo "worktree ready: $wt  [$branch] from $base_desc"

if [ "${SKIP_WORKTREE_SYNC:-0}" = "1" ]; then exit 0; fi
# delegate profile creation to the reconciler
exec "$(dirname "$0")/worktree_sync.py"
