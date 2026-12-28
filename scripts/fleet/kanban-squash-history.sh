#!/usr/bin/env bash
# kanban-squash-history.sh — one-time collapse of the hermes-kanban board repo.
#
#   DRY-RUN by default: prints the plan and current object counts, changes nothing.
#   EXECUTE=1 ... : performs the backup + orphan-snapshot rewrite + bare swap.
#
# Rewrites SHARED history. Read docs/RUNBOOK-kanban-history-squash.md first and
# satisfy every precondition there. Private, node-b-only repo; there is no GitHub
# or ngit remote for hermes-kanban.
#
# Env:
#   KANBAN_REPO   hub working clone      (default: ~/hermes-kanban)
#   KANBAN_BARE   hub bare (origin path) (default: ~/hermes-kanban-bare)
#   KANBAN_BRANCH branch to publish      (default: master)
#   BACKUP_ROOT   backup parent dir      (default: ~/backups)
#   EXECUTE=1     actually perform the rewrite
set -euo pipefail

REPO="${KANBAN_REPO:-$HOME/hermes-kanban}"
BARE="${KANBAN_BARE:-$HOME/hermes-kanban-bare}"
BRANCH="${KANBAN_BRANCH:-master}"
BACKUP_ROOT="${BACKUP_ROOT:-$HOME/backups}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

say() { printf '%s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

say "kanban-squash-history — $(date -u +%FT%TZ)"
say "  repo:   $REPO"
say "  bare:   $BARE"
say "  branch: $BRANCH"
say "  backup: $BACKUP_ROOT/kanban-squash-$TS"

[ -d "$BARE" ] || die "bare not found: $BARE (run on the hub host)"
[ -d "$REPO/.git" ] || die "working clone not found: $REPO"
git -C "$REPO" rev-parse --verify "$BRANCH" >/dev/null 2>&1 || die "no branch $BRANCH"

echo
say "current objects:"
git -C "$REPO" count-objects -v | sed 's/^/  /'

if [ "${EXECUTE:-0}" != "1" ]; then
  echo
  say "DRY-RUN. Planned actions:"
  say "  1. backup bare -> $BACKUP_ROOT/kanban-squash-$TS/kanban-all.bundle"
  say "  2. fresh scratch clone -> orphan snapshot commit of $BRANCH"
  say "  3. git init --bare new bare; push snapshot as refs/heads/$BRANCH"
  say "  4. mv $BARE -> $BARE.pre-squash-$TS ; mv new bare -> $BARE"
  say "  5. print per-node resync commands"
  say ""
  say "Re-run with EXECUTE=1 to perform it."
  exit 0
fi

# --- preconditions -----------------------------------------------------------
dirty="$(git -C "$REPO" status --porcelain)"
[ -z "$dirty" ] || die "working clone is dirty; reconcile it first"
[ ! -e "$REPO/.git/rebase-merge" ] && [ ! -e "$REPO/.git/rebase-apply" ] \
  || die "working clone has an in-progress rebase"

BACKUP="$BACKUP_ROOT/kanban-squash-$TS"
mkdir -p "$BACKUP"
SCRATCH="$(mktemp -d "${TMPDIR:-/tmp}/kanban-squash.XXXXXX")"
NEW_BARE="$BACKUP/new-bare.git"
trap 'rm -rf "$SCRATCH"' EXIT

git -C "$REPO" bundle create "$BACKUP/kanban-all.bundle" --all
git -C "$REPO" count-objects -v > "$BACKUP/count-objects.before.txt"
say "backup written: $BACKUP"

# --- orphan snapshot ---------------------------------------------------------
git clone --no-local "$BARE" "$SCRATCH"
git -C "$SCRATCH" checkout --quiet --orphan clean
git -C "$SCRATCH" add -A
git -C "$SCRATCH" -c user.name=hermes-kanban -c user.email=operator@example.com \
    commit --quiet -m "kanban: squashed snapshot $TS"
say "snapshot commit: $(git -C "$SCRATCH" rev-parse --short HEAD)"

# --- new bare + swap ---------------------------------------------------------
git init --quiet --bare "$NEW_BARE"
# preserve any real server-side config/hooks from the old bare
cp "$BARE/config" "$NEW_BARE/config" 2>/dev/null || true
if [ -d "$BARE/hooks" ]; then
  find "$BARE/hooks" -type f ! -name '*.sample' -exec cp {} "$NEW_BARE/hooks/" \; 2>/dev/null || true
fi
git -C "$SCRATCH" push --quiet "$NEW_BARE" "clean:refs/heads/$BRANCH"

mv "$BARE" "$BARE.pre-squash-$TS"
mv "$NEW_BARE" "$BARE"
say "swapped bare (old kept at $BARE.pre-squash-$TS)"

echo
say "new objects:"
git -C "$BARE" count-objects -v | sed 's/^/  /'
git -C "$SCRATCH" fsck --no-dangling >/dev/null && say "fsck: ok"
git -C "$SCRATCH" log --oneline --all | head -3 | sed 's/^/  /'

echo
say "NEXT — reset every clone (run on each host):"
say "  cd ~/hermes-kanban"
say "  git fetch origin && git reset --hard origin/$BRANCH"
say "  git reflog expire --expire=now --all && git gc --prune=now"
say ""
say "Rollback: mv $BARE $BARE.broken-$TS && mv $BARE.pre-squash-$TS $BARE"
