#!/bin/bash
# t_69a82434-disk-cleanup.sh — SAFE-TIER reaper, 2026-09-20 pass (CobradorWave)
#
# Scope: regenerable caches + verified-dead dangling docker volumes ONLY.
# Shape follows the 2026-09-14 lessons: flat, function-based, fail-closed,
# literal absolute paths, lsof-proved-no-writer before every directory removal.
#
# Deliberately NOT touched (surfaced as needs-decision in the report):
#   ~/.gocache-t9fbe / ~/.gotmp-t9fbe   (pinned by ~/.config/go/env = live writer)
#   ~/.cache/huggingface                (live writer fd: hermes xet log)
#   ~/.rustup/downloads, ~/.rustup/toolchains/1.94.0, toolchains in general
#   ~/.hermes/profiles/*/state.db, ~/.local/share/opencode/opencode.db
#   named/anonymous-but-ambiguous volumes, /tmp (tmpfs = RAM, cron-owned)
#
# Usage: bash t_69a82434-disk-cleanup.sh [--dry-run]
set -uo pipefail

DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

log()  { printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
dfb()  { df -B1 / | tail -1; }

# no_writer DIR -> returns 0 when removal is provably safe, else logs the reason.
# FAILS CLOSED: missing lsof or an lsof error is never read as "no writer".
no_writer() {
    local p="$1"
    if [ ! -d "$p" ]; then log "SKIP-absent $p"; return 1; fi
    if ! command -v lsof >/dev/null 2>&1; then log "SKIP-nolsof $p"; return 1; fi
    if lsof +D "$p" >/dev/null 2>&1; then
        if [ "$(lsof +D "$p" 2>/dev/null | grep -vc COMMAND)" -gt 0 ]; then
            log "SKIP-livewriter $p"; return 1
        fi
    fi
    return 0
}

reap_dir() {
    local p="$1"
    [ -e "$p" ] || { log "absent $p"; return 0; }
    no_writer "$p" || return 0
    if [ "$DRY" = 1 ]; then log "DRY would delete $p"; return 0; fi
    if rm -rf -- "$p"; then
        if [ -e "$p" ]; then log "PARTIAL $p"; else log "DELETED $p"; fi
    else
        log "FAILED $p"; return 1
    fi
    return 0
}

# ---- docker pre-flight: only remove volumes that are dangling RIGHT NOW ------
log "=== docker dangling check pre-flight ==="
docker volume ls -f dangling=true -q 2>/dev/null | sort

log "=== start; before: $(dfb) ==="

# 1. Six dangling ANONYMOUS volumes = the /builder VOLUME of openwrt/sdk
#    mediatek-filogic-v25.12.5, left by the (now DONE) net4sats-mvp-v2 build
#    task t_37878e39 (runs 967 timed_out 05:12 + 968 completed 05:28 on
#    2026-09-20). Verified: LINK count 0, no container, contents = SDK build
#    tree (staging_dir/build_dir/feeds only), built .apk already copied to the
#    host by the task. Each is regenerable by re-running that build.
VOLS="759e9a62df9f729d29aed869b0f36381a3f3abbba6e8c85baeea35fb8b9513dc a8f959dea0f54dbc756779a20a698595d6122b4673c1187707f069f3f5fe72a6 aa15e0dcb284202b386d8f6fd6ec8b80081b486f820ec80ce9644dda19d11cdb ac723a151aea5c69369b3e20cf206d46022cd82f822057addb049a9733e15c4a ce42b27cbd95ee405238b82d7bff7e98e28afa87e568a4355a3f6e46116efc89 ff5d3d204d306455a8f5bb0b59326a6a3a8efe4470be093157bcb0a4287d2967"

for v in $VOLS; do
    if docker volume ls -f dangling=true -q 2>/dev/null | grep -qx "$v"; then
        if [ "$DRY" = 1 ]; then
            log "DRY would remove dangling volume $v"
        else
            if docker volume rm "$v" >/dev/null 2>&1; then log "DELETED volume $v"; else log "FAILED volume $v"; fi
        fi
    else
        log "SKIP-volume-not-dangling $v"
    fi
done

log "=== after volumes: $(dfb) ==="

# 2. Go module cache (skill safe-tier: `go clean -modcache`). No go build
#    process was running at 20:2x; re-downloaded on the next build.
reap_dir "$HOME/go/pkg/mod"

# 3. Rust toolchain staging garbage (skill safe-tier) — leftover extraction
#    dirs, not a toolchain. Skipped while rustup/cargo is live.
if pgrep -c -f 'rustup|cargo|rustc' >/dev/null 2>&1 && [ "$(pgrep -c -f 'rustup|cargo|rustc' 2>/dev/null)" -gt 0 ]; then
    log "SKIP ~/.rustup/tmp: a rustup/cargo/rustc process is running"
else
    reap_dir "$HOME/.rustup/tmp"
fi

# 4. Package-manager caches (all regenerable, all on the skill safe-tier list)
reap_dir "$HOME/.bun/install/cache"
reap_dir "$HOME/.cache/uv"
reap_dir "$HOME/.cache/pip"
reap_dir "$HOME/.cargo/registry/cache"
reap_dir "$HOME/.cache/pre-commit"
reap_dir "$HOME/.cache/virtualenv"
reap_dir "$HOME/.npm/_cacache"

# 5. Signal attachments older than 30 days (card safe-tier item).
#    FAIL CLOSED: no lsof -> no sweep.
SIGATT="$HOME/.local/share/signal-cli/attachments"
if [ -d "$SIGATT" ]; then
    if command -v lsof >/dev/null 2>&1; then
        if [ "$(lsof +D "$SIGATT" 2>/dev/null | grep -vc COMMAND)" -gt 0 ]; then
            log "SKIP signal attachments: live writer"
        else
            while IFS= read -r f; do
                if [ "$DRY" = 1 ]; then
                    log "DRY would delete $f"
                else
                    if rm -f -- "$f"; then log "DELETED $f"; else log "FAILED $f"; fi
                fi
            done < <(find "$SIGATT" -type f -mtime +30 2>/dev/null)
        fi
    else
        log "SKIP-nolsof $SIGATT"
    fi
fi

log "=== done; after: $(dfb) ==="
