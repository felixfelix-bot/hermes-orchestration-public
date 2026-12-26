#!/bin/sh
# One-shot check-in reminder delivered by Hermes cron (no-agent).
cat <<'EOF'
Mini-PC HA check-in — 2026-11-05 09:00 CET

Bootstrap an OpenCode session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Read docs/plans/checkin-2026-11-05-mini-pc.md and investigate the Hermes control-plane HA work. Confirm whether the mini-PC has arrived; start with Phase A burn-in; do not promote or demote node-f without a drill."

Current context:
- HA design: one logical control plane, active/standby VM, 10-minute RTO.
- Primary: new mini-PC as KVM host.
- Standby: node-f, same qcow2, VM stopped.
- Offsite witness: node-c (lease + epoch).
- Live DBs stay on local NVMe; NAS only for backups/artifacts.
- Hardware ETA was 1–2 weeks from 2026-10-29.
- Roadmap: docs/plans/hermes-fleet-roadmap-2026-10-29.md
- Detailed design: docs/plans/hermes-control-plane-ha-2026-10-28.md
- Checklist: docs/plans/CHECKLIST-hermes-control-plane-ha-2026-10-28.md
- Full bootstrap context: docs/plans/checkin-2026-11-05-mini-pc.md
EOF
