#!/bin/sh
# One-shot archive reminder delivered by Hermes cron (no-agent).
cat <<'EOF'
Hermes archive reminder — 2026-11-12 09:00 CET

The 14-day grace for batch generated-20261029 ends today at 16:40 CET.
The archive timer runs daily at 06:30; the first post-grace run is
2026-11-13 06:30.

Verify before the run:
  ssh node-a 'python3 ~/.hermes/scripts/stale_batch.py status \
    --manifest ~/hermes-orchestration/state/fleet/stale_batches/generated-20261029.json --json'
  ssh node-a 'journalctl --user -u stale-batch-archive.service --since "-2 days" --no-pager | tail -20'

Expected now: count=1018, archive_due=0 (until 16:40).
Expected after 2026-11-13 06:30: archive_due=0 and archived entries only where
the card is still stale and not approved.

Do not archive or delete cards manually. The timer is the only archiver.
Reminder only; no action is taken by this job.
EOF
