#!/usr/bin/env bash
# test_ensure_worktree_base.sh — ensure-worktree never silently falls back to HEAD.
# Usage: tests/test_ensure_worktree_base.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENSURE="$REPO_ROOT/scripts/operator/ensure-worktree.sh"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

fails=0
check() { if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want rc=$2 got rc=$3)"; fails=$((fails+1)); fi; }
contains() { case "$3" in *"$2"*) echo "PASS $1";; *) echo "FAIL $1 (missing '$2')"; fails=$((fails+1));; esac; }
GITC=(git -c user.email=t@t -c user.name=t)

"${GITC[@]}" init -q -b master "$TMP/origin"
"${GITC[@]}" -C "$TMP/origin" commit -q --allow-empty -m base
"${GITC[@]}" clone -q "$TMP/origin" "$TMP/clone"
"${GITC[@]}" -C "$TMP/clone" checkout -q -b side
"${GITC[@]}" -C "$TMP/clone" commit -q --allow-empty -m foreign
# A remote-tracking origin/master ref models the fetched base in the hermetic test
# (never a local branch literally named origin/master — that makes the ref ambiguous).
"${GITC[@]}" -C "$TMP/clone" update-ref refs/remotes/origin/master \
  "$(git -C "$TMP/clone" rev-parse master)"

# Default base must be origin/master, even though the clone is on side.
out="$(bash "$ENSURE" --repo "$TMP/clone" --branch new/default --base-dir "$TMP/wts" 2>&1)"; rc=$?
check "default_base_exit0" 0 "$rc"
MB="$(git -C "$TMP/clone" merge-base new/default origin/master)"
TIP="$(git -C "$TMP/clone" rev-parse origin/master)"
check "default_base_origin_master" 0 "$([ "$MB" = "$TIP" ] && echo 0 || echo 1)"
if git -C "$TMP/clone" merge-base --is-ancestor side new/default 2>/dev/null; then
  echo "FAIL default_does_not_carry_side"; fails=$((fails+1))
else
  echo "PASS default_does_not_carry_side"
fi

# A missing explicit base is a hard exit 2, not a HEAD fallback.
bash "$ENSURE" --repo "$TMP/clone" --branch new/missing --base-branch no-such-ref --base-dir "$TMP/wts2" >/dev/null 2>&1
check "missing_base_exit2" 2 "$?"
if git -C "$TMP/clone" show-ref --verify --quiet refs/heads/new/missing; then
  echo "FAIL missing_base_no_branch_created"; fails=$((fails+1))
else
  echo "PASS missing_base_no_branch_created"
fi

# Explicit real base remains supported (stacked-PR callers).
bash "$ENSURE" --repo "$TMP/clone" --branch new/stacked --base-branch side --base-dir "$TMP/wts3" >/dev/null 2>&1
rc=$?; check "explicit_base_supported" 0 "$rc"
if git -C "$TMP/clone" merge-base --is-ancestor side new/stacked; then echo "PASS explicit_base_used"; else echo "FAIL explicit_base_used"; fails=$((fails+1)); fi

echo
if [ "$fails" -eq 0 ]; then echo "ALL PASS (test_ensure_worktree_base.sh)"; exit 0; fi
echo "$fails check(s) FAILED"; exit 1
