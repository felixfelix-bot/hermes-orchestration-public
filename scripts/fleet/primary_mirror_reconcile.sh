#!/usr/bin/env bash
# primary_mirror_reconcile.sh — keep the PRIMARY clone a clean mirror of origin/master.
#
# The primary (~/hermes-orchestration) is the live→repo mirror + deploy target
# (AGENTS.md D-162): it must NEVER be authored in. State commits come from the
# dedicated state worktree on branch `state/<node>` (I1/I2) and are merged to
# master by the manager (I3). This job resets the primary to origin/master,
# QUARANTINING (never discarding) any dirt first.
#
# Usage: primary_mirror_reconcile.sh [--apply]   (default: report only)
set -euo pipefail
REPO="${HERMES_ORCHESTRATION_REPO:-$HOME/hermes-orchestration}"
BRANCH="${PRIMARY_BRANCH:-master}"
APPLY=0; [ "${1:-}" = "--apply" ] && APPLY=1
cd "$REPO"
git fetch origin --quiet

cur="$(git rev-parse --abbrev-ref HEAD)"
if [ "$cur" != "$BRANCH" ]; then
  echo "primary-reconcile: primary is on '$cur', not '$BRANCH' — refusing to touch it" >&2
  exit 1
fi

dirty="$(git status --porcelain | wc -l)"
# Commits authored IN the primary (HEAD ahead of origin) are the D-162 violation
# and were previously discarded by `reset --hard` WITHOUT any backup when the
# tree happened to be clean. Detect them too, and always quarantine/tag them.
ahead="$(git rev-list --count "origin/$BRANCH..HEAD" 2>/dev/null || echo 0)"
if [ "$dirty" -gt 0 ] || [ "${ahead:-0}" -gt 0 ]; then
  echo "primary-reconcile: dirty=$dirty ahead=$ahead — authoring in the primary violates D-162:"
  # sed, not head: under `set -o pipefail`, `head` closes the pipe early on a
  # large dirty tree and git dies with SIGPIPE (141), aborting this script with
  # `set -e` BEFORE the quarantine/reset below — so the primary never healed.
  [ "$dirty" -gt 0 ] && git status --porcelain | sed -n '1,20p'
  [ "${ahead:-0}" -gt 0 ] && git log --oneline "origin/$BRANCH..HEAD" | sed -n '1,10p'
  if [ "$APPLY" = 1 ]; then
    ts="$(date -u +%Y%m%dT%H%M%SZ)"
    # Prefer the configured (offload) quarantine root, but never let an
    # unavailable mount block reconciliation: ~/.hermes/quarantine is a symlink
    # onto /mnt/node-b-lexar, and when that mount is down `mkdir -p` fails,
    # aborting the script and leaving the primary permanently dirty. Fall back
    # to a local dir when the configured root is unwritable.
    QROOT="${HERMES_QUARANTINE_ROOT:-$HOME/.hermes/quarantine}"
    if ! mkdir -p "$QROOT" 2>/dev/null || [ ! -w "$QROOT" ]; then
      QROOT="$HOME/.hermes/quarantine-local"
      mkdir -p "$QROOT"
      echo "primary-reconcile: quarantine root unavailable; using $QROOT" >&2
    fi
    Q="$QROOT/primary-$ts"; mkdir -p "$Q"
    git tag -f "backup/primary-auto-$ts" HEAD >/dev/null
    git diff --binary HEAD > "$Q/tracked.patch" 2>/dev/null || true
    git ls-files --others --exclude-standard -z 2>/dev/null \
      | tar --null -T - -czf "$Q/untracked.tgz" 2>/dev/null || true
    # Preserve the ahead commits as a bundle so a `reset --hard` never loses them.
    if [ "${ahead:-0}" -gt 0 ]; then
      git bundle create "$Q/ahead-commits.bundle" "origin/$BRANCH..HEAD" >/dev/null 2>&1 || true
    fi
    # 2026-10-13: ALSO publish the ahead commits to a durable REMOTE ref, so an
    # un-pushed merge survives even if this host's quarantine dir is lost. This
    # is the "never silently drop commits" guarantee: the work is always
    # recoverable from origin/rescue/primary-<ts>, not just a local tag.
    if [ "${ahead:-0}" -gt 0 ]; then
      _rescue="refs/heads/rescue/primary-$ts"
      if git push origin "HEAD:$_rescue" >/dev/null 2>&1; then
        echo "primary-reconcile: pushed ahead commits to origin/rescue/primary-$ts"
      else
        echo "primary-reconcile: WARNING could not push rescue ref (offline?) — commits in $Q/ahead-commits.bundle + tag backup/primary-auto-$ts" >&2
      fi
    fi
    git stash push --include-untracked -m "primary-auto-reconcile $ts" >/dev/null 2>&1 || true
    echo "quarantined -> $Q (tag backup/primary-auto-$ts)"
    # Surface the D-162 violation to the operator (best-effort).
    if [ -x "$HOME/.hermes/scripts/operator_alert.py" ]; then
      python3 "$HOME/.hermes/scripts/operator_alert.py" --topic primary-reconcile \
        --cooldown 3600 \
        --text "primary-reconcile: discarded dirty=$dirty ahead=$ahead from ~/hermes-orchestration (authoring in the primary violates D-162). Backup tag backup/primary-auto-$ts." \
        >/dev/null 2>&1 || true
    fi
    # Retention (config-as-code): this job runs hourly and would otherwise grow
    # ~240M/hour without bound. Keep the newest PRIMARY_QUARANTINE_KEEP
    # (default 3) primary-* dirs, legacy hermes-orchestration-primary-* artifacts,
    # and auto-reconcile backup tags.
    keep="${PRIMARY_QUARANTINE_KEEP:-3}"
    { ls -1dt "$QROOT"/primary-* 2>/dev/null || true; } \
      | sed -n "$((keep+1)),\$p" | while read -r _old; do rm -rf -- "$_old" 2>/dev/null || true; done || true
    { ls -1t "$QROOT"/hermes-orchestration-primary-* 2>/dev/null || true; } \
      | sed -n "$((keep+1)),\$p" | while read -r _old; do rm -f -- "$_old" 2>/dev/null || true; done || true
    { git tag -l "backup/primary-auto-*" | sort -r || true; } \
      | sed -n "$((keep+1)),\$p" | while read -r _ot; do git tag -d "$_ot" >/dev/null 2>&1 || true; done || true
  fi
fi

# Rescue refs are the off-git safety net for ahead commits, and they multiply
# hourly even when the primary is clean. Keep the newest PRIMARY_RESCUE_KEEP
# (default 3), archive the rest as tags first, then delete the remote ref.
# This must run on every --apply, not only when the primary itself is dirty.
if [ "$APPLY" = 1 ]; then
  rescue_keep="${PRIMARY_RESCUE_KEEP:-3}"
  { git for-each-ref --sort=-committerdate --format='%(refname:short)' \
      'refs/remotes/origin/rescue/primary-*' 2>/dev/null || true; } \
    | sed -n "$((rescue_keep+1)),\$p" | while read -r _ref; do
        [ -n "$_ref" ] || continue
        _rb="${_ref#origin/}"
        _sha="$(git rev-parse "$_ref" 2>/dev/null || true)"
        [ -n "$_sha" ] || continue
        _tag="refs/tags/archive/${_rb//\//-}"
        if ! git ls-remote --exit-code --tags origin "$_tag" >/dev/null 2>&1; then
          if git push origin "$_sha:$_tag" >/dev/null 2>&1; then
            echo "primary-reconcile: archived $_rb -> ${_tag#refs/tags/}"
          else
            echo "primary-reconcile: WARNING could not archive $_rb" >&2
            continue
          fi
        fi
        if git push origin --delete "$_rb" >/dev/null 2>&1; then
          echo "primary-reconcile: pruned $_rb"
        fi
      done || true
fi

echo "HEAD $(git rev-parse --short HEAD)  origin/$BRANCH $(git rev-parse --short "origin/$BRANCH")"
if [ "$APPLY" = 1 ]; then
  git reset --hard "origin/$BRANCH" >/dev/null
  git rev-list --left-right --count HEAD...origin/"$BRANCH"
  echo "primary reconciled to origin/$BRANCH"
fi
