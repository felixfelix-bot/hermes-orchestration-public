#!/bin/sh
# One-shot check-in reminder delivered by Hermes cron (no-agent).
cat <<'EOF'
Hermes check-in — 2026-10-30 09:00 CET

Bootstrap an OpenCode session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Read docs/plans/checkin-2026-10-30.md and investigate the Hermes fleet check-in. Verify the live state first; do not bulk-archive or delete cards without operator approval."

Current context:
- Burn controls: router hard cap is 402 / $2 per card / 24h; claim guard runs every 5m.
- Pending: C-19/B-25 (next burn report), M-15 (24h stale report observation).
- 1,018 generated cards were moved to blocked/stale as batch generated-20261029.
- Archive after 14-day grace: 2026-11-12, via stale-batch-archive.timer; never deleted.
- Market project is archived; node-f board-sync timer is disabled.
- Detailed commands, evidence, and guardrails are in docs/plans/checkin-2026-10-30.md.
EOF
