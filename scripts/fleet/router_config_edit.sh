#!/usr/bin/env bash
# router_config_edit.sh — the ONLY sanctioned way to touch a frozen router config.
#
# The live router registries (model_tiers.yaml, model_benchmarks.yaml,
# model_fallbacks.json, router_queue.json, flex_policy.json) are authority=repo,
# deployed 0444 by role 29. An in-place edit is drift: the repo-drift audit
# (repo_drift_cron.sh) reports DRIFTED_LIVE_NEWER and the next converge restores
# the repo copy. This wrapper exists for the narrow case where an operator must
# test a value on the live node WITHOUT pretending live is the source of truth:
#
#   router_config_edit.sh <file> --reason "why this cannot wait for a PR"
#
# It refuses without --reason, backs the file up, lifts the read-only bit, opens
# the editor, restores 0444 (even if the editor fails), and appends an audit row
# to ~/.hermes/state/router-edit-ledger.jsonl. It prints the mandatory follow-up:
# commit the same change to state/fleet/ and run scripts/deploy.sh.
#
# Env: HERMES_BOT_DIR (default ~/.hermes/bot), ROUTER_EDIT_LEDGER,
#      VISUAL/EDITOR (default vi). Exit 2 = usage/refusal, 1 = editor failed.
set -euo pipefail

BOT="${HERMES_BOT_DIR:-$HOME/.hermes/bot}"
LEDGER="${ROUTER_EDIT_LEDGER:-$HOME/.hermes/state/router-edit-ledger.jsonl}"
EDITOR_CMD="${VISUAL:-${EDITOR:-vi}}"

usage() {
  cat >&2 <<'EOF'
usage: router_config_edit.sh <file> --reason "why" [--editor CMD]

  <file>         live config path (relative paths resolve under ~/.hermes/bot)
  --reason TEXT  required: why this cannot go through the repo + PR + converge
  --editor CMD   override $VISUAL/$EDITOR (receives the file as last argument)
EOF
  exit 2
}

FILE=""
REASON=""
while [ $# -gt 0 ]; do
  case "$1" in
    --reason) [ $# -ge 2 ] || usage; REASON="$2"; shift 2 ;;
    --editor) [ $# -ge 2 ] || usage; EDITOR_CMD="$2"; shift 2 ;;
    -h|--help) usage ;;
    -*) echo "router_config_edit: unknown option: $1" >&2; usage ;;
    *) [ -z "$FILE" ] || usage; FILE="$1"; shift ;;
  esac
done
[ -n "$FILE" ] || usage
[ -n "$REASON" ] || { echo "router_config_edit: --reason is required" >&2; usage; }

case "$FILE" in
  /*) : ;;
  *) FILE="$BOT/$FILE" ;;
esac
[ -f "$FILE" ] || { echo "router_config_edit: no such file: $FILE" >&2; exit 2; }

BOT_ABS="$(cd "$BOT" 2>/dev/null && pwd -P || true)"
FILE_ABS="$(cd "$(dirname "$FILE")" && pwd -P)/$(basename "$FILE")"
case "$FILE_ABS" in
  "$BOT_ABS"/*) : ;;
  *) echo "router_config_edit: refusing to touch a file outside $BOT_ABS: $FILE_ABS" >&2; exit 2 ;;
esac

backup="$FILE_ABS.pre-edit-$(date +%Y%m%d-%H%M%S)"
cp -p "$FILE_ABS" "$backup"
before_sha="$(sha256sum "$FILE_ABS" | awk '{print $1}')"
mode_before="$(stat -c '%a' "$FILE_ABS")"

restore_mode() { chmod "$mode_before" "$FILE_ABS" 2>/dev/null || true; }
trap restore_mode EXIT

chmod u+w "$FILE_ABS"
echo "router_config_edit: $FILE_ABS (backup: $backup)" >&2
echo "router_config_edit: reason: $REASON" >&2

rc=0
# shellcheck disable=SC2086 # EDITOR_CMD is intentionally word-split (e.g. "code -w")
$EDITOR_CMD "$FILE_ABS" || rc=$?

restore_mode
trap - EXIT
after_sha="$(sha256sum "$FILE_ABS" | awk '{print $1}')"
mkdir -p "$(dirname "$LEDGER")"
python3 - "$LEDGER" "$FILE_ABS" "$REASON" "$before_sha" "$after_sha" "$mode_before" <<'PY'
import json
import os
import socket
import sys
from datetime import datetime, timezone

ledger, path, reason, before, after, mode = sys.argv[1:7]
row = {
    "ts": datetime.now(timezone.utc).isoformat(),
    "host": socket.gethostname(),
    "user": os.environ.get("USER", ""),
    "file": path,
    "reason": reason,
    "mode_before": mode,
    "sha256_before": before,
    "sha256_after": after,
    "changed": before != after,
    "repo_wins_on_next_converge": True,
}
with open(ledger, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(row, sort_keys=True) + "\n")
PY

if [ "$rc" -ne 0 ]; then
  echo "router_config_edit: editor exited $rc; mode restored, edit (if any) recorded" >&2
else
  cat >&2 <<EOF
router_config_edit: mode restored to $mode_before; audit row appended to $LEDGER
  NEXT: commit the same change to state/fleet/ and run scripts/deploy.sh —
  this live copy is DRIFTED_LIVE_NEWER and the next converge will restore it.
EOF
fi
exit "$rc"
