#!/usr/bin/env bash
# configctl-drift.sh — config-as-code gate: rebuild + drift response (plan §4.4).
#
# ONE entry point for both call sites, so the two wirings cannot drift apart:
#
#   * nightly sweep (scripts/engine/nightly_sweep.sh)
#       --clean-room --allow-drift   the repo must render the managed config
#                                    (unrenderable/lossy/non-deterministic/secret-
#                                    bearing -> fail); live divergence is reported
#                                    here but reconciled by the next call.
#       --respond                    high-risk divergence -> revert live + alert;
#                                    low-risk/adaptive -> adopt + commit. Non-zero
#                                    only when it could NOT reconcile.
#   * pre-deploy (scripts/fleet/run-converge.sh): --respond before the playbook,
#     so a deploy never pushes config over live divergence nobody meant to lose.
#
# Modes: default = `configctl drift` (detect only, rc 1 on any divergence).
# Documented options (--strict, --target, --actor, --reason, --keep, --json, ...)
# are forwarded to configctl.py, so an automated action stays attributable;
# unknown flags are refused (rc 2) rather than silently ignored.
#
# Alert sink: CONFIGCTL_ALERT (executable; the message is its $1). Defaults to
# this repo's configctl-alert.sh when present; configctl.py itself never guesses
# a channel.
set -uo pipefail

REPO="${CONFIGCTL_REPO:-$HOME/hermes-orchestration}"
PY="${CONFIGCTL_PY:-$HOME/.hermes/hermes-agent/venv/bin/python3}"
[ -x "$PY" ] || PY=python3

MODE="drift"
EXTRA=()
while [ "$#" -gt 0 ]; do
  arg="$1"; shift
  case "$arg" in
    --respond)    MODE="respond" ;;
    --clean-room) MODE="clean-room" ;;
    --render-only|--allow-drift|--json|--dry-run|--no-commit|--no-revert|--strict|--alert-always)
                  EXTRA+=("$arg") ;;
    --target|--actor|--reason|--keep)
      # Value-taking options are forwarded too: refusing them made documented
      # options unusable (rc 2) and left automated actions unattributable —
      # --actor/--reason are how the ledger says WHO converged live.
      if [ "$#" -eq 0 ]; then
        echo "configctl-drift: '$arg' needs a value" >&2
        exit 2
      fi
      EXTRA+=("$arg" "$1"); shift ;;
    --target=*|--actor=*|--reason=*|--keep=*)
                  EXTRA+=("$arg") ;;
    -h|--help)
      echo "usage: configctl-drift.sh [--respond | --clean-room [--render-only|--allow-drift]] [--json]"
      echo "  default: drift check (rc 1 on any divergence)"
      echo "  forwarded to configctl.py: --strict --target T --actor A --reason R --keep DIR"
      exit 0 ;;
    *)
      echo "configctl-drift: unknown flag '$arg'" >&2
      exit 2 ;;
  esac
done

CTL="$REPO/scripts/governance/configctl.py"
if [ ! -f "$CTL" ]; then
  echo "configctl-drift: configctl.py not found under $REPO" >&2
  exit 2
fi

if [ -z "${CONFIGCTL_ALERT:-}" ] && [ -x "$REPO/scripts/governance/configctl-alert.sh" ]; then
  CONFIGCTL_ALERT="$REPO/scripts/governance/configctl-alert.sh"
fi
export CONFIGCTL_REPO="$REPO"
[ -n "${CONFIGCTL_HOME:-}" ] && export CONFIGCTL_HOME
[ -n "${CONFIGCTL_ALERT:-}" ] && export CONFIGCTL_ALERT

"$PY" "$CTL" "$MODE" ${EXTRA[@]+"${EXTRA[@]}"}
rc=$?

if [ "$rc" -ne 0 ]; then
  echo "configctl-drift: $MODE reports an unresolved problem (rc=$rc) — live managed config != desired-state" >&2
  echo "  high-risk: configctl respond (revert) / PR;  low-risk: configctl respond (adopt + commit)" >&2
fi
exit "$rc"
