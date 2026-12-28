#!/bin/sh
# One-shot ops follow-up delivered by Hermes cron (no-agent).
cat <<'EOF'
Ops follow-up — nightly sweep clean-room defect — 2026-11-01 09:00 CET

Bootstrap a dedicated session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Investigate the remaining hermes-nightly-sweep failure on
  node-a. Verify configctl clean-room and live drift, then either fix the
  repo-rebuild defect or scope the failing check. Read
  docs/plans/checkin-2026-10-30-remediation.md first."

Context:
- hermes-nightly-sweep.service on node-a still exits 1 after the
  2026-10-30 remediation deploy (last run 2026-10-30 13:59:44).
- Log signature:
    configctl clean-room: DEFECT — the repo does not rebuild itself
    configctl-drift: clean-room reports an unresolved problem (rc=1)
    ... then `configctl drift: reconciled (nothing unresolved)`
- Files: scripts/engine/nightly_sweep.sh,
  scripts/governance/configctl-drift.sh, scripts/governance/configctl.py.
- Inspect:
    ssh node-a 'journalctl --user -u hermes-nightly-sweep.service -n 120 --no-pager'
    ssh node-a 'cd ~/hermes-orchestration && scripts/governance/configctl-drift.sh --clean-room --allow-drift'
- The retired-board live drift is already fixed; the remaining failure is the
  clean-room self-rebuild contract. Do not blanket-suppress the check.
EOF
