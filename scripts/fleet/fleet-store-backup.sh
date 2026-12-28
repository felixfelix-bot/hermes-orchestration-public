#!/usr/bin/env bash
# fleet-store-backup.sh — back up critical CobradorWave data into the encrypted
# restic repo, then replicate to the mirror repo(s). Run on CobradorWave.
# Repo password lives in ~/.hermes/keys/fleet-store/ (vaulted in state/sops).
# Replication set: node-e primary -> node-f replica. The DQ05 USB drive is excluded
# (USB-attached and unreliable; see PLAN-fleet-cold-storage-index notes).
set -u
KEYDIR="$HOME/.hermes/keys/fleet-store"
export RESTIC_PASSWORD_FILE="$KEYDIR/restic.password"
export RESTIC_FROM_PASSWORD_FILE="$KEYDIR/restic.password"
PRIMARY="sftp:node-e-store:/data/fleet-store/restic"
REPLICAS="sftp:node-f-store:/data/fleet-store/restic"
LOG="$HOME/.hermes/profiles/manager/logs/fleet-store-backup.log"
mkdir -p "$(dirname "$LOG")"
log() { printf '[%s] %s\n' "$(date -Is)" "$*" >>"$LOG"; }

log "run start"
if restic -r "$PRIMARY" backup \
      "$HOME/.hermes/keys" \
      "$HOME/.hermes/bot/zai_usage.db" \
      "$HOME/.hermes/bot/burn_attribution.db" \
      "$HOME/.hermes/bot/api_burn.db" \
      "$HOME/hermes-orchestration/state/sops" \
      "$HOME/secrets" \
      "$HOME/.hermes/config.yaml" \
      "$HOME/.hermes/cron" \
      --host node-a --tag fleet-critical --exclude-caches --quiet 2>>"$LOG"; then
  log "backup ok"
else
  log "backup FAILED"; exit 1
fi

restic -r "$PRIMARY" forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune 2>>"$LOG"
for R in $REPLICAS; do
  if restic -r "$R" copy --from-repo "$PRIMARY" 2>>"$LOG"; then
    restic -r "$R" forget --keep-daily 7 --keep-weekly 4 --keep-monthly 6 --prune 2>>"$LOG"
    log "copy+prune ok -> $R"
  else
    log "copy FAILED -> $R"
  fi
done
log "run done"
