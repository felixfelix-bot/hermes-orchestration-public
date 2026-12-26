#!/bin/bash
set -uo pipefail

BACKUP_DIR="/opt/tollgate/backups"
TIMESTAMP=$(date +%F_%H%M%S)
# Retention is CONFIGURABLE so a retention change is a config change, not a
# code edit. Default preserves the previous behaviour (4 days).
RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-4}"
ERRORS=0

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1"
}

bail() {
    log "ERROR: $1"
    ERRORS=$((ERRORS + 1))
}

mkdir -p "$BACKUP_DIR"/{strfry,ngit-relay,grasp,mints,routstr,caddy}

if [ -x /usr/local/bin/gen-backup-status.py ]; then
    /usr/local/bin/gen-backup-status.py > /dev/null 2>&1 && log "Pre-backup status written" || bail "gen-backup-status.py pre-run failed"
fi

log "Starting tollgate backup..."

# --- strfry export ---
if docker ps --format '{{.Names}}' | grep -q '^tollgate-strfry$'; then
    FINAL="$BACKUP_DIR/strfry/strfry_${TIMESTAMP}.jsonl.zst"
    log "Exporting strfry..."
    if docker exec tollgate-strfry /app/strfry export | zstd -q -T0 -3 -o "$FINAL"; then
        log "strfry export done: $FINAL"
    else
        rm -f "$FINAL"
        bail "strfry export failed"
    fi
else
    log "SKIP: strfry container not running"
fi

# --- ngit-relay export ---
if docker ps --format '{{.Names}}' | grep -q '^tollgate-ngit$'; then
    FINAL="$BACKUP_DIR/ngit-relay/ngit_${TIMESTAMP}.jsonl.zst"
    log "Exporting ngit-relay..."
    if docker exec tollgate-ngit /app/strfry export | zstd -q -T0 -3 -o "$FINAL"; then
        log "ngit-relay export done: $FINAL"
    else
        rm -f "$FINAL"
        bail "ngit-relay export failed"
    fi
else
    log "SKIP: ngit-relay container not running"
fi

# --- GRASP git mirror (incremental via rsync) ---
if [ -d "/opt/tollgate/grasp/data/git" ]; then
    log "Mirroring GRASP git repos (incremental rsync)..."
    GRASP_PREV="$BACKUP_DIR/grasp/git.prev"
    GRASP_CUR="$BACKUP_DIR/grasp/git"
    if [ -d "$GRASP_CUR" ]; then
        if [ -d "$GRASP_PREV" ]; then
            rm -rf "$GRASP_PREV"
        fi
        mv "$GRASP_CUR" "$GRASP_PREV"
    fi
    mkdir -p "$GRASP_CUR"
    if [ -d "$GRASP_PREV" ]; then
        rsync -a --delete --link-dest="$GRASP_PREV" "/opt/tollgate/grasp/data/git/" "$GRASP_CUR/"
    else
        rsync -a --delete "/opt/tollgate/grasp/data/git/" "$GRASP_CUR/"
    fi
    rm -rf "$GRASP_PREV"
    log "GRASP git mirror done"
else
    # LOUD, not silent (2026-10-09): the grasp SOURCE had VANISHED and this
    # branch only logged "SKIP", so the daily backup kept looking healthy while
    # the 11G mirror — 924 ngit repos with NO git remotes anywhere — silently
    # stopped being updated. A backup that silently stops backing up is worse
    # than no backup, because everyone keeps assuming it is there.
    bail "GRASP git dir MISSING: /opt/tollgate/grasp/data/git (the 11G mirror may now be the only copy)"
fi

# --- Mint SQLite databases ---
if [ -d "/opt/tollgate/mints" ]; then
    # FIXED 2026-10-09: this used `find ... -name '*.db'`, which matched NOTHING —
    # the mint hosts its DB inside the container volume, so the backup dir sat at
    # 0 files while everyone assumed payment infra was covered. What is actually
    # irreplaceable on the host is `mint_key` (the mint's identity/money secret)
    # plus registry.json; docker-compose.yml is needed to restore the stack.
    # Copy the per-mint directories wholesale instead of globbing for *.db.
    log "Copying mint data (mint_key, registry, compose, any db)..."
    rm -rf "$BACKUP_DIR/mints"/*
    cp -a "/opt/tollgate/mints/." "$BACKUP_DIR/mints/" 2>/dev/null
    _mint_keys=$(find "$BACKUP_DIR/mints" -name 'mint_key' 2>/dev/null | wc -l)
    if [ "$_mint_keys" -eq 0 ]; then
        bail "mints: no mint_key captured — payment infra is NOT backed up"
    else
        log "Mint data copied: $_mint_keys mint_key file(s)"
    fi
else
    bail "mints dir not found: /opt/tollgate/mints"
fi

# --- Routstr data ---
if [ -d "/opt/tollgate/routstr/data" ]; then
    log "Copying Routstr data..."
    rm -rf "$BACKUP_DIR/routstr"/*
    cp -a "/opt/tollgate/routstr/data/." "$BACKUP_DIR/routstr/"
    log "Routstr data copied"
else
    bail "Routstr dir not found: /opt/tollgate/routstr/data (stale copy from Jun 30 would be silently kept)"
fi

# --- Caddy certs ---
if [ -d "/opt/tollgate/caddy/data" ]; then
    log "Copying Caddy certs..."
    rm -rf "$BACKUP_DIR/caddy"/*
    cp -a "/opt/tollgate/caddy/data/." "$BACKUP_DIR/caddy/"
    log "Caddy certs copied"
else
    bail "Caddy data dir not found: /opt/tollgate/caddy/data"
fi

# --- Cleanup old backups ---
log "Cleaning up backups older than $RETENTION_DAYS days..."
find "$BACKUP_DIR" -type f \( -name '*.jsonl' -o -name '*.jsonl.zst' \) -mtime +$RETENTION_DAYS -delete 2>/dev/null || true
find "$BACKUP_DIR" -name '*.tmp' -type f -mtime +1 -delete 2>/dev/null || true

# --- Final status update ---
if [ -x /usr/local/bin/gen-backup-status.py ]; then
    /usr/local/bin/gen-backup-status.py > /dev/null 2>&1 && log "Post-backup status written" || bail "gen-backup-status.py post-run failed"
fi

if [ "$ERRORS" -gt 0 ]; then
    log "Backup complete with $ERRORS error(s)"
    # EXIT NON-ZERO. The original fell through to exit 0, so `systemctl status`
    # reported success no matter what failed — which is how a silently-empty
    # mints backup and a vanished grasp source both went unnoticed.
    exit 1
fi
log "Backup complete."
