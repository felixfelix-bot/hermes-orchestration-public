#!/usr/bin/env bash
# repo-consolidation.sh — daily driver: ensure consolidation PRs exist for every
# stranded branch, and land the ones the review lane approved with green CI.
#
# Never force-pushes. Mode via REPO_CONSOLIDATION_MODE
# (report|archive|reap|ensure-prs|land|ci-land); default: report.
set -uo pipefail
export LC_ALL=C LANG=C

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${REPO_CONSOLIDATION_MODE:-report}"
CONFIG="${REPO_CONSOLIDATION_CONFIG:-$HOME/hermes-orchestration/state/fleet/repo_consolidation.yaml}"
MAX_DELETE="${REPO_CONSOLIDATION_MAX_DELETE:-0}"
ONLY="${REPO_CONSOLIDATION_ONLY:-}"

ARGS=(--mode "$MODE" --config "$CONFIG")
case "$MAX_DELETE" in
  ''|*[!0-9]*) : ;;
  *) [ "$MAX_DELETE" -gt 0 ] && ARGS+=(--max-delete "$MAX_DELETE") ;;
esac
[ -n "$ONLY" ] && ARGS+=(--only "$ONLY")
[ "${REPO_CONSOLIDATION_FLEET_REPORT:-0}" = "1" ] && ARGS+=(--fleet-report)

for c in "$SCRIPT_DIR/repo_consolidate.py" \
         "$HOME/.hermes/scripts/repo_consolidate.py"; do
  if [ -f "$c" ]; then
    exec python3 "$c" "${ARGS[@]}"
  fi
done
echo "repo-consolidation: repo_consolidate.py not found" >&2
exit 1
