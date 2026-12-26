#!/bin/bash
# run-converge.sh — re-apply the canonical live-router config (role 29) on the
# fleet, from origin/master, WITHOUT trusting the controller checkout's state.
#
# Why: the canonical checkout (~/hermes-orchestration) once diverged with
# pre-PR copies and a converge clobbered the router fix. This script therefore
# runs the playbook from a throwaway detached worktree at origin/master, so the
# deployed code is always the merged code. It is idempotent: when nothing
# changed, `copy` does not fire and the proxy is not restarted.
#
# Intended for a */6h cron on the controller node. Transient problems (no repo,
# no origin/master, no gate script, playbook failure) are alerted and exited 0 so
# the cron itself never "fails" — EXCEPT a drift-gate refusal, which exits 3:
# that is a deploy deliberately skipped, and monitoring has to be able to tell a
# skipped converge from a successful one (review round 2, MINOR 9).
set -uo pipefail
# Prefer the canonical repos/ checkout. The legacy ~/hermes-orchestration clone
# can be stale; deploying from its old origin/master silently reverted the live
# router (observed 2026-12-17). Allow an explicit override for tests/ops.
if [ -d "$HOME/repos/hermes-orchestration/.git" ]; then
    DEFAULT_REPO="$HOME/repos/hermes-orchestration"
else
    DEFAULT_REPO="$HOME/hermes-orchestration"
fi
REPO="${HERMES_CONVERGE_REPO:-$DEFAULT_REPO}"
LOG="${HERMES_CONVERGE_LOG:-$HOME/.hermes/logs/hermes-converge.log}"
ALERT="$HOME/.hermes/scripts/operator_alert.py"
mkdir -p "$(dirname "$LOG")"

alert() {
    echo "[converge] $*" >> "$LOG"
    if [ -x "$ALERT" ]; then
        python3 "$ALERT" --topic hermes-converge --cooldown 21600 \
            --text "hermes-converge: $*" >> "$LOG" 2>&1
    fi
}

[ -d "$REPO/.git" ] || { echo "[converge] no repo at $REPO" >> "$LOG"; alert "no repo at $REPO"; exit 0; }
# Never deploy a cached/stale origin/master after a failed fetch: skip and alert.
if ! git -C "$REPO" fetch origin -q 2>>"$LOG"; then
    alert "git fetch origin failed in $REPO — skipping deploy (stale origin/master refused)"
    exit 0
fi
git -C "$REPO" rev-parse -q --verify origin/master >/dev/null 2>&1 \
    || { alert "cannot resolve origin/master"; exit 0; }

WT="$(mktemp -d)"
cleanup() { git -C "$REPO" worktree remove --force "$WT" >/dev/null 2>&1; }
trap cleanup EXIT

if ! git -C "$REPO" worktree add --detach "$WT" origin/master -q 2>>"$LOG"; then
    alert "could not create worktree at origin/master"
    exit 0
fi

SHA="$(git -C "$WT" rev-parse --short HEAD)"
echo "[converge] $(date -Is) playbook-live-router.yml @ $SHA" >> "$LOG"

# --- config-as-code drift gate (plan §4.4): reconcile BEFORE the deploy -------
# A converged deploy writes the repo's router config onto live. Doing that while
# the managed config carries unresolved divergence would clobber a live change
# nobody meant to lose, so respond first (high-risk -> revert + alert;
# low-risk/adaptive -> adopt + commit) and refuse to deploy if it cannot.
#
# The gate wrapper is the controller checkout's own script (the cron's wiring);
# the config + configctl it EXECUTES come from the merged worktree via
# CONFIGCTL_REPO=$WT, so the drift verdict is always computed against merged
# desired-state. Absent gate (feature not merged yet) is a warning, not a block:
# a pre-deploy gate must never strand the fleet on a missing script.
GATE="$REPO/scripts/governance/configctl-drift.sh"
[ -f "$GATE" ] || GATE="$WT/scripts/governance/configctl-drift.sh"
if [ -f "$GATE" ]; then
    export CONFIGCTL_REPO="$WT"
    echo "[converge] $(date -Is) configctl drift gate (--respond) @ $SHA" >> "$LOG"
    if gate_out="$(bash "$GATE" --respond 2>&1)"; then
        echo "[converge] $(date -Is) configctl drift: reconciled" >> "$LOG"
    else
        gate_rc=$?
        alert "configctl drift gate refused (rc=$gate_rc) — skipping the deploy"
        echo "[converge] $(date -Is) drift gate output: $gate_out" >> "$LOG"
        # exit 3 = the deploy was SKIPPED by the drift gate. Exiting 0 here made
        # a skipped converge indistinguishable from a successful one, so a gate
        # that stays broken is a permanently silent no-deploy (review round 2,
        # MINOR 9). Transient/pre-deploy-host problems still exit 0 above: this
        # is the one outcome the operator must be able to see in the cron status.
        exit 3
    fi
else
    echo "[converge] $(date -Is) WARN: configctl-drift.sh absent @ $SHA — no drift gate" >> "$LOG"
fi

( cd "$WT" && ANSIBLE_ROLES_PATH="$WT/roles" \
    ansible-playbook -i inventory.ini playbook-live-router.yml \
    -e repo_dir="$WT" >> "$LOG" 2>&1 )
rc=$?
echo "[converge] $(date -Is) rc=$rc sha=$SHA" >> "$LOG"
[ "$rc" -eq 0 ] || alert "playbook-live-router.yml failed rc=$rc sha=$SHA"
exit 0
