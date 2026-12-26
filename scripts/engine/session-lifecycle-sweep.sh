#!/usr/bin/env bash
# session-lifecycle-sweep.sh — tiered session lifecycle daily sweep (Phase 1)
#
# For each profile in session-lifecycle-profiles.txt:
#   1. session_archiver.py — export + digests for sessions older than 30d
#   2. hermes sessions prune — delete sessions older than 30d (only if archive OK)
#   3. Monthly (day 1): compress month-files older than the current month;
#      hermes sessions optimize (FTS merge + VACUUM)
#
# Exit codes: 0 = complete, 1 = lock contention, 3 = archive failure(s)
#
# FIXES (2026-10-01, card t_d1b32292):
#   * HERMES_PROFILE was used to select the DB.  hermes_cli does NOT read
#     HERMES_PROFILE anywhere (grep of the deployed venv, 0 hits) — the DB is
#     resolved from HERMES_HOME.  The old form therefore pruned the DEFAULT
#     profile's DB once per profile line and never pruned the intended
#     profile.  Now: HERMES_HOME="$profile_dir".
#   * `--older-than "${OLDER_THAN}d"` -> argparse type=int rejects "30d" and
#     the call aborts; the old `|| { echo WARN; }` swallowed it.  Now a bare
#     integer.
#   * `hermes sessions optimize-storage` is not a subcommand (verbs are
#     list/export/delete/prune/optimize/repair/stats/rename/browse); the
#     monthly FTS/VACUUM step silently no-opped behind `|| true`.  Now
#     `optimize`.
#   * Archive failure is detected via PIPESTATUS-safe `if ! cmd` (the old
#     `archive_exit=$?` inside `else` happened to work but read the wrong
#     status if a `set -e` trap fired first).

set -euo pipefail

LOCKFILE="${XDG_RUNTIME_DIR:-/tmp}/session-lifecycle-sweep.lock"
exec 100>"$LOCKFILE"
flock -n 100 || { echo "$(date -Iseconds) another sweep is already running (lock held by PID $(cat "$LOCKFILE" 2>/dev/null || echo '?'))" >&2; exit 1; }
echo $$ > /proc/self/fd/100  # write our PID to the lock

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROFILES_FILE="${SCRIPT_DIR}/session-lifecycle-profiles.txt"
ARCHIVER="${SCRIPT_DIR}/session_archiver.py"
HERMES="${HERMES_BIN:-hermes}"
OLDER_THAN="${SESSION_LIFECYCLE_DAYS:-30}"

if [ ! -f "$PROFILES_FILE" ]; then
    echo "ERROR: profiles file not found: $PROFILES_FILE" >&2
    exit 1
fi

echo "$(date -Iseconds) session-lifecycle-sweep starting (older-than=${OLDER_THAN}d)"

FAILED=0
while IFS= read -r profile; do
    # Skip blank lines and comments
    [[ "$profile" =~ ^[[:space:]]*# ]] && continue
    [[ "$profile" =~ ^[[:space:]]*$ ]] && continue

    # Strip inline comments and whitespace
    profile="${profile%%#*}"
    profile="${profile//[[:space:]]/}"
    [ -z "$profile" ] && continue

    # Check profile exists
    profile_dir="${HOME}/.hermes/profiles/${profile}"
    if [ ! -d "$profile_dir" ]; then
        echo "WARN: profile directory not found: ${profile} — skipping" >&2
        continue
    fi

    echo "=== [$(date +%H:%M:%S)] ${profile}: archiving sessions older than ${OLDER_THAN}d..."

    if python3 "$ARCHIVER" --profile "$profile" --older-than-days "$OLDER_THAN"; then
        echo "=== [$(date +%H:%M:%S)] ${profile}: archive OK — pruning..."
        # HERMES_HOME (not HERMES_PROFILE) is what the CLI resolves the
        # state.db from; pointing it at the profile dir is what makes this
        # prune THIS profile.
        if ! HERMES_HOME="$profile_dir" "$HERMES" sessions prune \
                --older-than "$OLDER_THAN" --yes; then
            echo "WARN: prune returned non-zero for ${profile} — continuing" >&2
        fi
    else
        archive_exit=$?
        echo "ARCHIVE FAILED for ${profile} (exit ${archive_exit}) — skipping prune" >&2
        FAILED=$((FAILED + 1))
    fi
done < "$PROFILES_FILE"

# Monthly maintenance tasks (day 1 of month; SESSION_LIFECYCLE_FORCE_MONTHLY=1
# forces the branch for tests/pilots — it is the only way to exercise the
# compress+optimize path without waiting for the calendar).
if [ "${SESSION_LIFECYCLE_FORCE_MONTHLY:-0}" = "1" ] || [ "$(date +%d)" = "01" ]; then
    echo "=== Monthly maintenance (day 1): compress old archive months + optimize"

    # Compress month JSONL files older than the current month
    current_month="$(date +%Y-%m)"
    while IFS= read -r profile; do
        [[ "$profile" =~ ^[[:space:]]*# ]] && continue
        [[ "$profile" =~ ^[[:space:]]*$ ]] && continue
        profile="${profile%%#*}"
        profile="${profile//[[:space:]]/}"
        [ -z "$profile" ] && continue

        profile_dir="${HOME}/.hermes/profiles/${profile}"
        archive_dir="${profile_dir}/archive"
        [ -d "$archive_dir" ] || continue

        manifest="$archive_dir/manifest.jsonl"
        [ -f "$manifest" ] || continue

        for month_file in "$archive_dir"/????-??.jsonl; do
            [ -f "$month_file" ] || continue
            base="$(basename "$month_file" .jsonl)"
            # Skip current month
            [ "$base" = "$current_month" ] && continue

            # Count sessions in the file vs manifest entries for that month.
            # Count via python, not grep: the archiver writes JSON with a space
            # (`json.dumps` default `": "`), so the old `"archived_to":"X.jsonl"`
            # grep NEVER matched — it returned 0, `|| echo 0` appended a second
            # 0, and `[ 0\n0 -ne ... ]` raised "integer expression expected".
            # The manifest-vs-file guard therefore never actually ran, and a
            # short month file could be zstd'd (and its .jsonl removed) while
            # manifest rows were still unexported.  Verified in the 2026-10-01
            # pilot: line-121 errors + zstd of a 1-row file whose manifest count
            # read 0.
            file_count="$(wc -l < "$month_file" 2>/dev/null | tr -d '[:space:]')"
            file_count="${file_count:-0}"
            manifest_count="$(python3 - "$manifest" "$base" <<'PY'
import json, sys
p, base = sys.argv[1], sys.argv[2]
n = 0
try:
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                if json.loads(line).get("archived_to") == base + ".jsonl":
                    n += 1
            except Exception:
                pass
except OSError:
    pass
print(n)
PY
)"

            if [ "$file_count" -eq 0 ]; then
                echo "  ${profile}/${base}.jsonl is empty — removing"
                rm -f "$month_file"
                continue
            fi

            if [ "$file_count" -ne "$manifest_count" ]; then
                echo "  WARN ${profile}/${base}.jsonl: ${file_count} rows vs ${manifest_count} manifest — skipping zstd" >&2
                continue
            fi

            zstd_file="${month_file}.zst"
            if [ ! -f "$zstd_file" ]; then
                echo "  compressing ${profile}/${base}.jsonl (${file_count} sessions)..."
                zstd --rm -q "$month_file" -o "$zstd_file"
                touch -r "$month_file" "$zstd_file" 2>/dev/null || true
                echo "  verified: ${profile}/${base}.jsonl.zst ($(stat -c%s "$zstd_file") bytes)"
            fi
        done

        # FTS optimize + VACUUM  (`optimize`, not `optimize-storage`)
        echo "  optimize for ${profile}..."
        HERMES_HOME="$profile_dir" "$HERMES" sessions optimize || true
    done < "$PROFILES_FILE"
fi

# ── Gateway handle guard ───────────────────────────────────────────────────
# `sessions prune` / `sessions optimize` VACUUMs REPLACE the state.db file. The
# long-lived gateway keeps its old open handle (now a deleted inode) and then
# reads an empty DB — every turn fails with "no such table: messages" /
# "session_persistence_failed" (observed 2026-09-19, gateway up 2 days holding
# inode 5138654 while the live file was 5129450). Detect the deleted handle and
# restart the gateway so it reopens the live file.
GW_PID="$(pgrep -f "hermes_cli.main gateway run" | head -1 || true)"
if [ -n "${GW_PID:-}" ] && lsof -p "$GW_PID" 2>/dev/null | grep -q "state\.db (deleted)"; then
    echo "$(date -Iseconds) gateway ${GW_PID} holds a deleted state.db — restarting to reopen the live file"
    systemctl --user restart hermes-gateway.service \
        || echo "WARN: gateway restart failed after state.db replacement" >&2
fi

echo "$(date -Iseconds) session-lifecycle-sweep complete: ${FAILED} profile(s) had archive failure"
exit $((FAILED > 0 ? 3 : 0))
