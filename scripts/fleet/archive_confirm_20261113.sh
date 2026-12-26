#!/bin/sh
# One-shot archive confirmation delivered by Hermes cron (no-agent).
cat <<'EOF'
Hermes archive confirmation — 2026-11-13 09:00 CET

The first post-grace archive run was scheduled for 06:30 today. Verify:

  ssh node-a 'python3 ~/.hermes/scripts/stale_batch.py status \
    --manifest ~/hermes-orchestration/state/fleet/stale_batches/generated-20261029.json --json'
  ssh node-a 'journalctl --user -u stale-batch-archive.service --since "2026-11-13 06:00" --no-pager | tail -20'
  ssh node-a 'cat ~/.hermes/bot/stale_report.json'

Confirm:
- archived entries were only cards still stale and not operator-approved;
- approved/ready cards were skipped;
- no card or manifest was deleted;
- the daily stale report remains count=0 for actionable >30d cards.

If the archive did not run or archived something unexpected, escalate to the
operator. Do not re-run destructive actions manually.
EOF
