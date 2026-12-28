#!/usr/bin/env bash
# docker-reclaim-cron.sh — cron entrypoint for docker_reclaim.sh.
#
# WHY THIS WRAPPER EXISTS: `hermes cron create --script X` takes a script NAME
# only, with no arguments. Registering docker_reclaim.sh directly therefore ran
# it in its REPORT-ONLY default — a weekly no-op that reclaimed nothing while
# looking like it worked (caught 2026-10-09 on the TollGate VPS). The wrapper
# makes the cron actually apply the safe tier, and keeps --apply explicit and
# visible in the repo rather than hidden in a scheduler field.
exec "$(dirname "$0")/docker_reclaim.sh" --apply
