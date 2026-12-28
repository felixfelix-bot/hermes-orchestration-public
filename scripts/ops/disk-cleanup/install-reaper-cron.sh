#!/usr/bin/env bash
# install-reaper-cron.sh — install (idempotently) the nightly build-artifact reaper
# ---------------------------------------------------------------------------
# 1. copies the wrapper + policy engine to a stable, non-worktree location
#    ($HOME/.hermes/scripts/disk-cleanup/) - the repo copy stays the source of
#    truth, worktrees are disposable;
# 2. adds the off-peak crontab entry (default 04:00 daily, --execute).  The
#    blessed production args since 2026-09-19 are
#        --include-blocked --blocked-stale-days 30
#    (Felix 2026-09-13: the blocked tier is approved but conservative at 30d).
#    They are NOT the default of the script itself (dry-run/plan keeps the
#    blocked tier off so it can be inspected separately); pass them explicitly,
#    e.g.  --extra-args '--include-blocked --blocked-stale-days 30';
# 3. prints the shas of the installed copies for the record.
#
# Usage: bash install-reaper-cron.sh [--cron "0 4 * * *"] [--extra-args "..."]
set -uo pipefail
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${REAPER_INSTALL_DIR:-$HOME/.hermes/scripts/disk-cleanup}"
CRON_SPEC="0 4 * * *"
EXTRA_ARGS=""
TAG="worktree-build-artifact-reaper"

while [ $# -gt 0 ]; do
  case "$1" in
    --cron) CRON_SPEC="${2:-}"; shift ;;
    --extra-args) EXTRA_ARGS="${2:-}"; shift ;;
    *) echo "usage: $(basename "$0") [--cron '0 4 * * *'] [--extra-args '--include-blocked']" >&2; exit 2 ;;
  esac
  shift
done

mkdir -p "$DEST"
cp -f "$SRC_DIR/worktree-build-artifact-reaper.sh" "$DEST/"
cp -f "$SRC_DIR/reaper_plan.py" "$DEST/"
chmod +x "$DEST/worktree-build-artifact-reaper.sh"

CMD="/bin/bash \$HOME/.hermes/scripts/disk-cleanup/worktree-build-artifact-reaper.sh --execute"
[ -n "$EXTRA_ARGS" ] && CMD="$CMD $EXTRA_ARGS"
LINE="$CRON_SPEC $CMD >> \$HOME/.hermes/logs/worktree-build-reaper.cron.out 2>&1 # $TAG"
TMP_CRON="$(mktemp /tmp/reaper-crontab.XXXXXX)"
crontab -l >"$TMP_CRON" 2>/dev/null || true
if grep -q "$TAG" "$TMP_CRON"; then
  # refresh an existing entry instead of duplicating it
  grep -v "$TAG" "$TMP_CRON" >"$TMP_CRON.new" && mv -f "$TMP_CRON.new" "$TMP_CRON"
  action="updated"
else
  action="installed"
fi
printf '%s\n' "$LINE" >>"$TMP_CRON"
crontab "$TMP_CRON"
rm -f "$TMP_CRON" "$TMP_CRON.new"

printf '== reaper install %s ==\n' "$(date -Is)"
printf 'dest      %s\n' "$DEST"
printf 'cron      %s (%s)\n' "$LINE" "$action"
printf 'installed crontab entry:\n'
crontab -l | grep "$TAG"
printf 'shas:\n'
sha256sum "$DEST/worktree-build-artifact-reaper.sh" "$DEST/reaper_plan.py" \
          "$SRC_DIR/worktree-build-artifact-reaper.sh" "$SRC_DIR/reaper_plan.py"
printf 'self-test of installed copy:\n'
"$DEST/worktree-build-artifact-reaper.sh" --self-test
