#!/bin/sh
# Daily report-mode scan of every non-archived board. It never changes a card.
set -eu
exec /usr/bin/env python3 "$HOME/.hermes/scripts/stale_work_guard.py" \
  report --all-boards --active-only --json \
  --write "$HOME/.hermes/bot/stale_report.json"
