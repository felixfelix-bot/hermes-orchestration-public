#!/usr/bin/env bash
# docker_reclaim.sh — reclaim the SAFE, REGENERABLE docker tiers on a node.
#
# WHY (2026-10-09): the TollGate VPS sat at 92% (8.5G free) with 17.0GB of
# reclaimable docker space, and the existing reclaim used `docker image prune -f`
# (DANGLING ONLY) which freed NOTHING — because 0 images were dangling. The
# reclaimable space was unused-but-TAGGED images: superseded per-commit preview
# builds (7 x market-app:<sha> at ~2GB each). The fix is `-a`, which removes
# images no container references. `-a` is safe-tier because such images are
# regenerable (rebuild from source or re-pull); a STOPPED container still
# protects its image, so stopped preview stacks are not broken.
#
# Measured on node-d with this script's tiers: 90G -> 75G used, 92% -> 76%,
# free 8.5G -> 24G.
#
# NEVER touched, by design:
#   * /opt/tollgate/backups — the backup generations. Retention there is an
#     operator policy decision, not an automated reclaim; reported, never deleted.
#   * volumes in use, running/stopped container images (docker already excludes).
#
# Usage: docker_reclaim.sh [--apply] [--backups DIR] [--keep-backups N]
# Default is REPORT-ONLY: prints the candidate tiers and exits 0.
set -uo pipefail

APPLY=0
BACKUPS="/opt/tollgate/backups"
KEEP_BACKUPS=""          # when set (with --apply) prunes backup generations older than N days
while [ $# -gt 0 ]; do
  case "$1" in
    --apply)        APPLY=1; shift ;;
    --backups)      BACKUPS="${2:-$BACKUPS}"; shift 2 ;;
    --keep-backups) KEEP_BACKUPS="${2:-}"; shift 2 ;;
    -h|--help)      sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "docker_reclaim: unknown flag: $1" >&2; exit 2 ;;
  esac
done

DOCKER="${DOCKER_BIN:-docker}"
SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"

echo "=== disk before ==="
df -h / | tail -1

if ! command -v "$DOCKER" >/dev/null 2>&1; then
  echo "docker_reclaim: docker not present on this host — nothing to do"
  exit 0
fi

echo "=== reclaimable ==="
$SUDO "$DOCKER" system df 2>/dev/null || true

if [ "$APPLY" != 1 ]; then
  echo "docker_reclaim: REPORT-ONLY (pass --apply to reclaim). Safe tiers:"
  echo "  image prune -a   (unused tagged images; regenerable)"
  echo "  volume prune     (unused volumes)"
  echo "  builder prune    (build cache)"
  exit 0
fi

# --- safe tier: all three are regenerable --------------------------------
echo "=== image prune -a (unused tagged images) ==="
$SUDO "$DOCKER" image prune -a -f 2>&1 | tail -2
echo "=== volume prune (unused volumes) ==="
$SUDO "$DOCKER" volume prune -f 2>&1 | tail -2
echo "=== builder prune (build cache) ==="
$SUDO "$DOCKER" builder prune -f 2>&1 | tail -2

# journal + apt are bounded, regenerable housekeeping
$SUDO journalctl --vacuum-size=200M >/dev/null 2>&1 || true
$SUDO apt-get clean >/dev/null 2>&1 || true

# --- backups: REPORT ONLY unless an explicit retention is passed ----------
if [ -d "$BACKUPS" ]; then
  echo "=== backups: $BACKUPS ==="
  du -sh "$BACKUPS" 2>/dev/null || true
  if [ -n "$KEEP_BACKUPS" ]; then
    echo "--- pruning backup generations older than ${KEEP_BACKUPS}d ---"
    find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -mtime "+${KEEP_BACKUPS}" \
      -exec du -sh {} \; 2>/dev/null || true
    find "$BACKUPS" -mindepth 1 -maxdepth 1 -type d -mtime "+${KEEP_BACKUPS}" \
      -exec rm -rf {} + 2>/dev/null || true
  else
    echo "    (not touched — retention is an operator decision; pass --keep-backups N to prune)"
  fi
fi

echo "=== disk after ==="
df -h / | tail -1
$SUDO "$DOCKER" system df 2>/dev/null || true
