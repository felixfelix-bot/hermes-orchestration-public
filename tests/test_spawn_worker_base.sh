#!/usr/bin/env bash
# test_spawn_worker_base.sh — regression test for the worktree-base incident fix.
#
# 2026-10-09: two PRs were cut from worktrees with NO start point, so they
# branched from the primary clone's checkout (open PR #431) and silently
# carried its commits. spawn_worker.sh must now base every new branch on
# origin/master (or BASE_REF), warn loudly on HEAD, and never silently fall
# back.
#
# Usage: tests/test_spawn_worker_base.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SPAWN="$REPO_ROOT/scripts/engine/spawn_worker.sh"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

fails=0
check() { # check <name> <expected-rc> <actual-rc>
  if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want rc=$2 got rc=$3)"; fails=$((fails+1)); fi
}
contains() { # contains <name> <needle> <haystack>
  case "$3" in *"$2"*) echo "PASS $1";; *) echo "FAIL $1 (missing '$2')"; fails=$((fails+1));; esac
}

GITC=(git -c user.email=t@t -c user.name=t)

# --- throwaway origin with a master branch ------------------------------------
"${GITC[@]}" init -q -b master "$TMP/origin"
cd "$TMP/origin"
"${GITC[@]}" commit -q --allow-empty -m "m1"
"${GITC[@]}" commit -q --allow-empty -m "m2"
TIP="$(git rev-parse HEAD)"

"${GITC[@]}" clone -q "$TMP/origin" "$TMP/clone"
# The clone sits on an unrelated side branch — exactly the incident setup:
# the "primary clone" was checked out on another open PR's branch.
"${GITC[@]}" -C "$TMP/clone" checkout -q -b pr/some-open-pr
"${GITC[@]}" -C "$TMP/clone" commit -q --allow-empty -m "foreign commit on the open PR"

# 1. default: the new worktree branch MUST be based on origin/master
out="$(SKIP_WORKTREE_SYNC=1 "$SPAWN" "$TMP/clone" pr/new-work "$TMP/wts/new" 2>&1)"; rc=$?
check "spawn_exit0" 0 "$rc"
MB="$(git -C "$TMP/clone" merge-base pr/new-work "$TIP")"
check "based_on_origin_master_tip" 0 "$([ "$MB" = "$TIP" ] && echo 0 || echo 1)"
if git -C "$TMP/clone" merge-base --is-ancestor pr/some-open-pr pr/new-work 2>/dev/null; then
  echo "FAIL foreign_not_reachable (open-PR branch IS reachable from the new branch)"; fails=$((fails+1))
else
  echo "PASS foreign_not_reachable"
fi
contains "prints_base" "from origin/master" "$out"

# 2. BASE_REF=HEAD: honoured, but the warning must be printed
err="$(BASE_REF=HEAD SKIP_WORKTREE_SYNC=1 "$SPAWN" "$TMP/clone" pr/head-work "$TMP/wts/head" 2>&1 >/dev/null)"; rc=$?
check "head_base_exit0" 0 "$rc"
contains "head_base_warns" "WARNING" "$err"

# 3. an unresolvable BASE_REF must fail hard, not fall back to HEAD
BASE_REF=refs/heads/does-not-exist SKIP_WORKTREE_SYNC=1 "$SPAWN" "$TMP/clone" pr/bad "$TMP/wts/bad" >/dev/null 2>&1
check "bad_base_fails" 1 "$?"
if git -C "$TMP/clone" show-ref --verify --quiet refs/heads/pr/bad 2>/dev/null; then
  echo "FAIL bad_base_no_branch_created (branch was created anyway)"; fails=$((fails+1))
else
  echo "PASS bad_base_no_branch_created"
fi

# 4. an existing local branch is reused (free the worktree first — git's
#    one-checkout-per-branch rule is not what we are testing here)
git -C "$TMP/clone" worktree remove "$TMP/wts/new" --force 2>/dev/null || true
git -C "$TMP/clone" worktree prune
out="$(SKIP_WORKTREE_SYNC=1 "$SPAWN" "$TMP/clone" pr/new-work "$TMP/wts/reuse" 2>&1)"; rc=$?
check "existing_branch_reused" 0 "$rc"
contains "existing_branch_note" "existing branch" "$out"

echo
if [ "$fails" -eq 0 ]; then echo "ALL PASS (test_spawn_worker_base.sh)"; exit 0; fi
echo "$fails check(s) FAILED"; exit 1
