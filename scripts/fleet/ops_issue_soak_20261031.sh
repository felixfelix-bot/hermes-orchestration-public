#!/bin/sh
# One-shot ops follow-up delivered by Hermes cron (no-agent).
cat <<'EOF'
Ops follow-up — fleet soak re-check after the 24h window — 2026-10-31 13:15 CET

Bootstrap a dedicated session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Re-check fleet-soak-check after the 24h window. Confirm the 17
  events were the 2026-10-29 burn-stop interventions and that no new storm
  occurred. If new events appeared, identify the guard and open a card.
  Read docs/plans/checkin-2026-10-30-remediation.md first."

Context:
- 2026-10-30 12:23:39: SOAK FAIL (last 24h): storms=17
  {'soft_freeze': 8, 'hard_kill': 7, 'quarantine': 2, 'recover': 2}
  workers=0 load/cpu=0.38 waste=0.0
- This matched the 2026-10-29 burn-stop cleanup (soft freeze / hard kill /
  quarantine / recover), not a new incident.
- Script: scripts/fleet/fleet_soak_check.py
- Log: ~/.hermes/logs/system-bleed-guard.log
- Command:
    ssh node-a 'python3 ~/.hermes/scripts/fleet_soak_check.py --hours 24 --json'
- Expected after the window: 0 events. If not, inspect the log lines and
  decide whether a new guard/card is needed.
EOF
