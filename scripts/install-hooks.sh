#!/usr/bin/env bash
# Install git hooks for secret detection.
#
# Preference order (t_0d27779f, 2026-09-23):
#   1. the FLEET gate at ${GIT_HOOKS_DIR:-$HOME/.git-hooks} when installed
#   2. the vendored copy in .githooks/ otherwise
#
# Why prefer the fleet file: the fleet pre-push (GATE 4) CHAINS the repository's
# own hook, so whatever this symlink points at is executed IN ADDITION to the
# fleet hook. A vendored copy that has drifted behind the fleet revision then
# re-imposes the old behaviour on every push — measured live 2026-09-23: the
# 2026-09-13 vendored copy printed the matched line verbatim and judged
# `<sha>~50..<sha>` instead of the range the push introduces, refusing a
# legitimate push and reproducing retired values in its refusal. With the fleet
# file on both sides of the chain the fleet hook recognises it (readlink -f
# equality) and does not chain at all, so the gates run once from one source of
# truth.
#
# The copy in .githooks/ is not deleted: it is the standalone fallback for a host
# where the fleet gate is not installed. Keep it byte-identical to
# scripts/security/cred-h3/hooks/ — tests/hooktest.sh section 14 fails if it
# drifts.
#
# The hooks directory is resolved through GIT (--git-common-dir), never as
# "$REPO_ROOT/.git/hooks": in a linked worktree `.git` is a FILE, so that path
# does not exist and the install silently did nothing (measured: the stale
# 2026-09-13 symlink survived a supposedly successful run from worktree
# t_0d27779f-repo, and the next push was chained into the old hook).
set -uo pipefail

REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || {
    echo "not a git repository" >&2; exit 2; }
HOOKS_SRC="$REPO_ROOT/.githooks"
FLEET="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"

# GIT's hooks dir (worktree-safe). --git-path hooks would return core.hooksPath
# when that is set, which must NOT be used here: writing the fleet's own path as
# a symlink to itself is the one way to break the gate.
COMMON=$(git rev-parse --git-common-dir 2>/dev/null) || COMMON=""
case "$COMMON" in
    "") echo "cannot resolve the git common dir" >&2; exit 2 ;;
    /*) ;;
    *)  COMMON="$REPO_ROOT/$COMMON" ;;
esac
GIT_HOOKS="$COMMON/hooks"

if [ -d "$GIT_HOOKS" ] && [ -d "$FLEET" ] \
   && [ "$(cd "$GIT_HOOKS" && pwd -P)" = "$(cd "$FLEET" && pwd -P)" ]; then
    echo "SKIP: this repository IS the fleet hooks dir ($GIT_HOOKS) — nothing to link"
    exit 0
fi

RC=0
for hook in pre-commit pre-push; do
    SOURCE="$HOOKS_SRC/$hook"
    TARGET="$GIT_HOOKS/$hook"
    if [ -f "$FLEET/$hook" ]; then
        ln -sfn "$FLEET/$hook" "$TARGET" || { echo "FAILED: $hook -> $FLEET/$hook" >&2; RC=1; continue; }
        echo "Installed: $hook -> $FLEET/$hook (fleet gate, single source of truth)"
    elif [ -f "$SOURCE" ]; then
        chmod +x "$SOURCE"
        ln -sfn "$SOURCE" "$TARGET" || { echo "FAILED: $hook -> $SOURCE" >&2; RC=1; continue; }
        echo "Installed: $hook -> $SOURCE (vendored fallback: no fleet gate at $FLEET)"
    else
        echo "SKIP: $hook — neither $FLEET/$hook nor $SOURCE exists" >&2
        RC=1
    fi
done
exit $RC
