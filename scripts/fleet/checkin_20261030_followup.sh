#!/bin/sh
# One-shot M-15 follow-up reminder delivered by Hermes cron (no-agent).
cat <<'EOF'
Hermes check-in follow-up — 2026-10-30 17:00 CET

The strict 24h window for M-15 closed at 16:42. Verify live state:

  ssh node-a 'cat ~/.hermes/bot/stale_report.json'
  ssh node-a 'stat -c "%y" ~/.hermes/bot/stale_report.json'

Expected: count=0, already_stale=1026, rows=[] (no actionable ready/review).
If clean, close M-15 and append the timestamp to:
  docs/plans/CHECKLIST-market-retirement-2026-10-29.md

Also re-check the 09:00 burn report and the archive timer:
  hermes -p manager cron list | grep -A8 burn-report
  ssh node-a 'python3 ~/.hermes/scripts/stale_batch.py status \
    --manifest ~/hermes-orchestration/state/fleet/stale_batches/generated-20261029.json --json'

Archive remains due after 2026-11-12 16:40; first daily run 2026-11-13 06:30.
Do not archive or delete cards manually. Details:
  docs/plans/checkin-2026-10-30.md
EOF
