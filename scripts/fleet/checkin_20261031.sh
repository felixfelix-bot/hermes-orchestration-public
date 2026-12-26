#!/bin/sh
# One-shot next-day check-in delivered by Hermes cron (no-agent).
cat <<'EOF'
Hermes check-in — 2026-10-31 09:00 CET

Bootstrap an OpenCode session:
  cd ~/hermes-orchestration
  git pull --ff-only origin master
  opencode
  Prompt: "Verify the Hermes fleet after the 2026-10-29 burn/stale cleanup. Read docs/plans/checkin-2026-10-30.md and confirm M-15, the 06:15 stale report, the 09:00 burn report, and that the archive timer is still pending until 2026-11-12 16:40."

Expected state:
- M-15: node-a stale report count=0, actionable_ready_review_30d=0.
- Burn: 24h spend remains far below the $63.57 incident baseline, no paid
  Codex/Kimi leakage.
- Archive: generated-20261029 count=1018, archive_due=0 until 2026-11-12.
- Market: boards archived; fork-pr-steward disabled.
- Claim guard: active on node-a every 5m.

Archive reminder: 2026-11-12 09:00 CET; first archive run 2026-11-13 06:30.
Do not bulk-archive or delete cards without operator approval.
EOF
