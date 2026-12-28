#!/usr/bin/env bash
# sweep_legacy_secret_hooks.sh — find and re-point pathological secret-scan hooks.
#
# The 2026-10-08 hook-cost incident: several repos still vendor a `.githooks/`
# secret scanner that regenerates expensive git output once per pattern inside a
# loop -- pre-commit `git diff --cached -- "$file"` inside (files x patterns),
# pre-push `git log -p --all` inside (patterns). A 123-file merge commit exceeded
# 9 MINUTES through that hook. This tool finds those repos and (with --apply)
# re-points their git hooks at the fleet gate (~/.git-hooks) so one fixed hook is
# used everywhere.
#
# Default is DRY-RUN: it only reports. Detection is by the pathological
# signature, not by "is this repo off the fleet gate" — a repo may legitimately
# carry its own hooks; the fleet pre-push chains them (GATE 4).
#
# Usage:
#   scripts/security/sweep_legacy_secret_hooks.sh            # report only
#   scripts/security/sweep_legacy_secret_hooks.sh --apply     # re-point/fix flagged repos
#
# Apply mode picks one of two targets automatically:
#   * fleet gate present (~/.git-hooks/pre-push) -> symlink .git/hooks to it
#   * no fleet gate                              -> overwrite .githooks/ with the
#     versioned standalone single-pass pair (hooks/legacy/), keeping the repo's
#     own .secret-patterns.txt
#
# Knobs:
#   SWEEP_ROOT=<dir>          root to scan               (default $HOME)
#   SWEEP_MAX_DEPTH=<n>       find depth                 (default 5)
#   SWEEP_LIMIT=<n>           stop after n repos (0=all, default 0)
#   SWEEP_DEADLINE=<sec>      whole-run cap              (default 600)
#   SWEEP_MODE=auto|link|standalone   apply target       (default auto)
#   SWEEP_ALLOW_DIRTY=1       also touch repos with a dirty tree (default 0)
#   GIT_HOOKS_DIR=<dir>       fleet gate dir             (default $HOME/.git-hooks)
set -uo pipefail

ROOT="${SWEEP_ROOT:-$HOME}"
MAX_DEPTH="${SWEEP_MAX_DEPTH:-5}"
LIMIT="${SWEEP_LIMIT:-0}"
DEADLINE="${SWEEP_DEADLINE:-600}"
FLEET="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
MODE="${SWEEP_MODE:-auto}"
SWEEP_ALLOW_DIRTY="${SWEEP_ALLOW_DIRTY:-0}"
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LEGACY="$SELF_DIR/cred-h3/hooks/legacy"
APPLY=0
for a in "$@"; do [ "$a" = "--apply" ] && APPLY=1; done

START=$SECONDS
SCANNED=0
FLAGGED=0
FIXED=0
ERRORS=0
RESULT="${SWEEP_RESULT:-$HOME/.hermes/bot/legacy-secret-hooks.jsonl}"
mkdir -p "$(dirname "$RESULT")" 2>/dev/null || true
: > "$RESULT"

# pathological_signature <file> -> 0 if the O(patterns) design is present
pathological_signature() {
    local f="$1"
    [ -f "$f" ] || return 1
    grep -qE 'git log -p --all' "$f" 2>/dev/null && return 0
    if grep -qF 'git diff --cached -- "$file"' "$f" 2>/dev/null; then return 0; fi
    if grep -qE '(while IFS= read -r pattern|for pattern)' "$f" 2>/dev/null \
       && grep -qE '(git log -p|git diff --cached)' "$f" 2>/dev/null; then
        return 0
    fi
    return 1
}

# stale_gate_copy <file> -> 0 if this is a fleet-hook file sitting in .git/hooks
# as a REGULAR FILE instead of a symlink to the fleet gate. The gate CHAINS the
# repo's own hook, so such a copy runs with $SELF_DIR = .git/hooks, finds none of
# the gate's sibling files, and fails CLOSED on every commit/push (measured on
# CobradorWave 2026-10-08). Must be re-pointed or removed.
stale_gate_copy() {
    local f="$1"
    [ -f "$f" ] && [ ! -L "$f" ] || return 1
    grep -qE 'Fleet pre-commit hook|Fleet pre-push hook|CHAIN_REPO_HOOKS|cred_gate\.sh' "$f" 2>/dev/null
}

# repo_hook <common-dir> <name> — the installed hook path (symlink or file)
installed_hook() {
    local common="$1" name="$2"
    if [ -e "$common/hooks/$name" ] || [ -L "$common/hooks/$name" ]; then
        printf '%s' "$common/hooks/$name"
    fi
}

repoint() {
    local repo="$1" common="$2"
    local ts; ts="$(date +%Y%m%d%H%M%S)"

    # Prefer the fleet gate when it is installed.
    if [ "$MODE" != "standalone" ] && [ -f "$FLEET/pre-commit" ] && [ -f "$FLEET/pre-push" ]; then
        mkdir -p "$common/hooks"
        for h in pre-commit pre-push; do
            if [ -f "$common/hooks/$h" ] && [ ! -L "$common/hooks/$h" ] \
               && ! cmp -s "$common/hooks/$h" "$FLEET/$h"; then
                cp -p "$common/hooks/$h" "$common/hooks/$h.bak-$ts" 2>/dev/null || true
            fi
            rm -f "$common/hooks/$h"
            ln -sfn "$FLEET/$h" "$common/hooks/$h"
        done
        git -C "$repo" config --unset core.hooksPath 2>/dev/null || true
        return 0
    fi

    # No fleet gate: deploy the versioned standalone single-pass pair in place.
    [ "$MODE" = "link" ] && return 1
    [ -f "$LEGACY/pre-commit" ] && [ -f "$LEGACY/pre-push" ] || return 1
    mkdir -p "$repo/.githooks"
    for h in pre-commit pre-push; do
        if [ -f "$repo/.githooks/$h" ] && ! cmp -s "$repo/.githooks/$h" "$LEGACY/$h"; then
            cp -p "$repo/.githooks/$h" "$repo/.githooks/$h.bak-$ts" 2>/dev/null || true
        fi
        cp -f "$LEGACY/$h" "$repo/.githooks/$h"
        chmod +x "$repo/.githooks/$h"
    done
    git -C "$repo" config core.hooksPath .githooks 2>/dev/null || true
    if [ ! -f "$repo/.secret-patterns.txt" ]; then
        printf 'WARN    %s has no .secret-patterns.txt — the standalone hooks scan nothing until one is seeded\n' "$repo"
    fi
    return 0
}

json_field() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }

printf 'scanning %s (depth %s) for legacy secret-scan hooks...\n' "$ROOT" "$MAX_DEPTH"
while IFS= read -r gitdir; do
    repo="$(dirname "$gitdir")"
    [ "$(basename "$repo")" = "." ] && continue
    if [ "$LIMIT" -gt 0 ] && [ "$SCANNED" -ge "$LIMIT" ]; then break; fi
    if [ $((SECONDS - START)) -ge "$DEADLINE" ]; then
        printf 'DEADLINE reached after %s repos\n' "$SCANNED"; break
    fi
    SCANNED=$((SCANNED + 1))

    common="$(git -C "$repo" rev-parse --git-common-dir 2>/dev/null || echo .git)"
    case "$common" in /*) ;; *) common="$repo/$common" ;; esac

    # Never rewrite a managed/deploy checkout: its .githooks is versioned and an
    # in-place edit would dirty the tree (repo_drift_check quarantines it). Also
    # skip a repo with a dirty working tree unless explicitly allowed, so a sweep
    # does not pile edits onto uncommitted work.
    if [ "$SWEEP_ALLOW_DIRTY" != "1" ] \
       && [ -n "$(git -C "$repo" status --porcelain 2>/dev/null | head -1)" ]; then
        continue
    fi

    hit_files=""
    for cand in \
        "$repo/.githooks/pre-commit" "$repo/.githooks/pre-push" \
        "$(installed_hook "$common" pre-commit)" "$(installed_hook "$common" pre-push)"; do
        [ -n "$cand" ] || continue
        # a symlink into the fleet gate is healthy, never flagged
        if [ -L "$cand" ] && [ "$(readlink -f "$cand" 2>/dev/null)" = "$(readlink -f "$FLEET/$(basename "$cand")" 2>/dev/null)" ]; then
            continue
        fi
        if pathological_signature "$cand" || stale_gate_copy "$cand"; then
            hit_files="${hit_files}${cand}"$'\n'
        fi
    done

    if [ -n "$hit_files" ]; then
        FLAGGED=$((FLAGGED + 1))
        printf 'LEGACY  %s\n' "$repo"
        printf '%s' "$hit_files" | grep -v '^$' | sed 's/^/          /'
        if [ "$APPLY" = 1 ]; then
            if repoint "$repo" "$common"; then
                FIXED=$((FIXED + 1))
                if [ "$MODE" != "standalone" ] && [ -f "$FLEET/pre-commit" ]; then
                    printf '          -> .git/hooks symlinked to %s\n' "$FLEET"
                else
                    printf '          -> .githooks/ replaced with the standalone single-pass pair (%s)\n' "$LEGACY"
                fi
            fi
        fi
        printf '{"repo":"%s","files":"%s","applied":%s}\n' \
            "$(json_field "$repo")" "$(json_field "$(printf '%s' "$hit_files" | tr '\n' ',')")" \
            "$([ "$APPLY" = 1 ] && echo true || echo false)" >> "$RESULT"
    fi
done < <(find "$ROOT" -maxdepth "$MAX_DEPTH" -name .git -type d 2>/dev/null \
            | grep -vE "node_modules|/\.cache/|/\.git/|\.bak-|/hermes-orchestration|/\.hermes/hermes-agent|/worktrees/")

printf '\nscanned=%s flagged=%s fixed=%s errors=%s mode=%s result=%s\n' \
    "$SCANNED" "$FLAGGED" "$FIXED" "$ERRORS" "$MODE" "$RESULT"
if [ "$APPLY" = 0 ] && [ "$FLAGGED" -gt 0 ]; then
    if [ "$MODE" != "standalone" ] && [ -f "$FLEET/pre-commit" ]; then
        printf 'dry-run: re-run with --apply to symlink the flagged repos to %s\n' "$FLEET"
    else
        printf 'dry-run: re-run with --apply to replace .githooks/ via %s\n' "$LEGACY"
    fi
fi
exit 0
