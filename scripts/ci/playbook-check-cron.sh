#!/usr/bin/env bash
# playbook-check-cron.sh — nightly unattended pre-merge playbook check (D-143).
#
# Registered by role 15-quality-gates as a `no_agent` script cron (ZERO tokens)
# with `--deliver origin` (operator delivery — a monitor must never be local-only).
#
# Anomaly-only watchdog contract (cron-llm-escalation carve-out #2):
#   * healthy run  -> NOTHING on stdout, exit 0 (pure silence)
#   * new/changed failure -> one concise report, exit 0
#   * same failure repeated -> silent (dedup by sha256 of the failure output,
#     per the "surface the error once" rule)
#   * recovery -> a single RECOVERED line, then silence again
# exit 0 always: a non-zero exit from a no_agent cron with deliver=origin makes
# the scheduler format an error alert (which needs LLM quota and can mask the
# real failure behind a "provider quota limit" error).
#
# Runs the FULL governance check (`--full`): it is measured unbounded for merge
# time (~10min+) but fine overnight, and catching a broken
# playbook-governance.yml task is exactly the point of this job.
set -uo pipefail

REPO=""
for cand in "${HERMES_ORCH_REPO:-}" "$HOME/hermes-orchestration" \
            "$HOME/.hermes/hermes-agent"; do
  [ -n "$cand" ] || continue
  if [ -x "$cand/scripts/ci/check_playbooks.sh" ]; then REPO="$cand"; break; fi
done
if [ -z "$REPO" ]; then
  echo "playbook_check: FAIL — cannot locate scripts/ci/check_playbooks.sh (set HERMES_ORCH_REPO)"
  exit 0
fi
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/playbook-check"
mkdir -p "$STATE_DIR"
SIG_FILE="$STATE_DIR/last-failure.sha256"

out="$("$REPO/scripts/ci/check_playbooks.sh" --repo "$REPO" --full \
        --max-seconds "${PLAYBOOK_CHECK_MAX_SECONDS:-1800}" --cron 2>&1)"
rc=$?

if [ "$rc" -eq 0 ]; then
  if [ -f "$SIG_FILE" ]; then
    rm -f "$SIG_FILE"
    echo "playbook_check: RECOVERED — the nightly pre-merge playbook check passes again."
  fi
  exit 0
fi

sig="$(printf '%s' "$out" | sha256sum | awk '{print $1}')"
if [ -f "$SIG_FILE" ] && [ "$(cat "$SIG_FILE" 2>/dev/null)" = "$sig" ]; then
  exit 0   # identical failure already surfaced — stay silent
fi
printf '%s\n' "$sig" > "$SIG_FILE"
echo "playbook_check: FAIL — nightly pre-merge playbook check (new/unchanged-detected failure)"
printf '%s\n' "$out"
exit 0
