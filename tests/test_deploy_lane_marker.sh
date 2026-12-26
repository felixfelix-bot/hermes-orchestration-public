#!/usr/bin/env bash
# Test the SHA-bound marker logic of deploy-lane-when-idle.sh in isolation.
#
# Why this test exists: the original marker was a zero-byte file tested with
# `[ -f "$MARKER" ] && exit 0`, which silenced the watchdog FOREVER after its
# first success. Every later engine commit then merged to master and never
# deployed -- "merged but not in effect". The marker must re-arm on a NEW SHA
# and must report a blocker once instead of spinning silently.
#
# RED   : marker holds an OLD sha -> script must NOT exit silently; it reports.
# GREEN : marker holds the CURRENT target sha -> script exits silently.
# ONCE  : second run with the same blocker -> silent (report_once).
set -uo pipefail
SCRIPT="${1:-$(dirname "$0")/../state/manager/scripts/deploy-lane-when-idle.sh}"
[ -f "$SCRIPT" ] || { echo "FAIL: script not found: $SCRIPT"; exit 2; }

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
TR="$T/repo"; TS="$T/state"; TB="$T/bot"
mkdir -p "$TR/scripts/engine" "$TS" "$TB"

# Minimal repo with a ref named origin/master holding the board files.
git -C "$TR" init -q -b work
git -C "$TR" config user.email t@t; git -C "$TR" config user.name t
printf 'router-v2\n' > "$TR/scripts/engine/flat_router.py"
printf 'proxy-v2\n'  > "$TR/scripts/engine/zai_proxy.py"
git -C "$TR" add -A; git -C "$TR" commit -qm base
git -C "$TR" update-ref refs/remotes/origin/master HEAD
DEPSHA=$(git -C "$TR" rev-parse origin/master)

# Live tree deliberately DIFFERENT so the parity short-circuit cannot fire and
# the script falls through to the precondition/report path.
printf 'router-v1\n' > "$TB/flat_router.py"
printf 'proxy-v1\n'  > "$TB/zai_proxy.py"

run() { DEPLOY_LANE_REPO="$TR" DEPLOY_LANE_STATE="$TS" DEPLOY_LANE_BOT="$TB" \
        bash "$SCRIPT" 2>&1; }

fail=0
ok() { echo "  PASS  $1"; }
no() { echo "  FAIL  $1"; fail=1; }

# --- GREEN: marker == target SHA -> silent exit 0 -------------------------
printf '%s' "$DEPSHA" > "$TS/openai-codex-lane-deployed"
out=$(run); rc=$?
[ -z "$out" ] && ok "GREEN: marker at current SHA -> silent (rc=$rc)" \
              || no "GREEN: expected silence, got: $(printf '%s' "$out" | head -2)"

# --- RED: marker at an OLD sha -> must report, not silence ----------------
printf '%s' "0000000000000000000000000000000000000000" > "$TS/openai-codex-lane-deployed"
out=$(run)
printf '%s' "$out" | grep -q "openai_codex lane deploy" \
  && ok "RED: stale marker -> watchdog reports (un-silenced)" \
  || no "RED: stale marker stayed silent -> job would be dead forever"

# --- ONCE: same blocker on a second tick -> silent ------------------------
out2=$(run)
[ -z "$out2" ] && ok "ONCE: repeat blocker on next tick -> silent (no spinning)" \
               || no "ONCE: repeated blocker re-reported: $(printf '%s' "$out2" | head -2)"

echo
[ "$fail" = 0 ] && echo "RESULT: 3/3 PASS" || echo "RESULT: FAILURES PRESENT"
exit "$fail"
