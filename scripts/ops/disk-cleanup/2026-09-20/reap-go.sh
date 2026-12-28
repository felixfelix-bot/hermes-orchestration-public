#!/bin/bash
# t_69a82434-disk-cleanup-go.sh — finish the Go module cache removal.
#
# Why a second script: `rm -rf ~/go/pkg/mod` failed partway because the Go
# module cache marks files 0444 (read-only) by design. The 2026-09-12 reviewed
# script (safe-tier-cleanup.sh, origin/ops/disk-cleanup-2026-09-14) removed them
# only after `chmod -R u+w`. Same remedy here — the failure was a permission
# artifact, not a live writer or a timeout.
set -uo pipefail
log() { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

log "=== before: $(df -B1 / | tail -1) ==="
if [ -d "$HOME/go/pkg/mod" ]; then
    du -sh "$HOME/go/pkg/mod" 2>/dev/null
    if command -v lsof >/dev/null 2>&1; then
        if [ "$(lsof +D "$HOME/go/pkg/mod" 2>/dev/null | grep -vc COMMAND)" -gt 0 ]; then
            log "SKIP-livewriter $HOME/go/pkg/mod"
        else
            chmod -R u+w "$HOME/go/pkg/mod" 2>/dev/null
            rm -rf -- "$HOME/go/pkg/mod"
            if [ -e "$HOME/go/pkg/mod" ]; then log "PARTIAL $HOME/go/pkg/mod"; else log "DELETED $HOME/go/pkg/mod"; fi
        fi
    else
        log "SKIP-nolsof $HOME/go/pkg/mod"
    fi
else
    log "absent $HOME/go/pkg/mod"
fi
log "=== after: $(df -B1 / | tail -1) ==="
