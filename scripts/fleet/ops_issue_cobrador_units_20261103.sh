#!/bin/sh
# One-shot ops follow-up delivered by Hermes cron (no-agent).
cat <<'EOF'
Ops follow-up — CobradorWave failed-unit triage — 2026-11-03 09:00 CET

Bootstrap a dedicated session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Triage the remaining failed user units on node-a:
  bench-wifi-off, snap.firmware-updater.firmware-notifier, and anything new.
  Decide fix vs retire with evidence; do not mask a real fleet guard.
  Read docs/plans/checkin-2026-10-30-remediation.md first."

Context:
- List:
    ssh node-a 'systemctl --user --failed --no-legend'
    ssh node-a 'journalctl --user -u bench-wifi-off.service -n 80 --no-pager'
    ssh node-a 'journalctl --user -u snap.firmware-updater.firmware-notifier.service -n 40 --no-pager'
- Known: bench-wifi-off is the bench idle WiFi-off watchdog (its ssh to the
  lab router can fail when the bench is off); snap firmware notifier is OS
  noise. fleet-soak-check and hermes-nightly-sweep have their own reminders.
- Decide: fix the unit, mark it non-fatal, or retire it with a documented
  reason. Read back the unit state from node-a, not the playbook recap.
- Do not mask a guard that protects the metered WAN.
EOF
