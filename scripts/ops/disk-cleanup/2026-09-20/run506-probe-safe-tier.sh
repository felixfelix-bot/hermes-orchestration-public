#!/bin/bash
# t_69a82434 (run 506) — READ-ONLY safe-tier survey. Performs no deletion.
# Prints raw byte sizes so the caller can decide; every path is literal.
set -u
H="$HOME"

echo "### df -B1 /"
df -B1 / | tail -1
echo "### df -h /"
df -h / | tail -1
echo "### now"
date +%FT%T%z
echo

echo "### safe-tier candidate dirs (bytes via du -sb)"
for p in "$H/.bun/install/cache" "$H/.cache/uv" "$H/.cache/pip" "$H/.npm/_cacache" \
         "$H/.cargo/registry/cache" "$H/.cache/pre-commit" "$H/.cache/virtualenv" \
         "$H/.rustup/tmp" "$H/go/pkg/mod" "$H/.gradle" "$H/.cache/typescript" \
         "$H/.cache/deno" "$H/.cache/huggingface" "$H/.cache/ms-playwright" \
         "$H/.cache/go-build" "$H/.cache/opencode"; do
  if [ -e "$p" ]; then
    printf '%14s  %s\n' "$(du -sb "$p" 2>/dev/null | cut -f1)" "$p"
  else
    printf '%14s  %s\n' "ABSENT" "$p"
  fi
done
echo

echo "### ad-hoc Go cache override dirs in \$HOME"
for d in "$H"/.gocache-* "$H"/.gotmp-* "$H"/.cache-gocache-*; do
  if [ -d "$d" ]; then
    printf '%14s  %s\n' "$(du -sb "$d" 2>/dev/null | cut -f1)" "$d"
  fi
done
echo "go env overrides (config):"
grep -E 'GOCACHE|GOTMPDIR' "$H/.config/go/env" 2>/dev/null || echo "  (no ~/.config/go/env)"
echo

echo "### state.db corruption-copy census (gates.json/skill pattern)"
find "$H/.hermes/profiles" -name 'state.db.corrupted-*' 2>/dev/null
find "$H/.hermes/profiles" \( -name 'state.db.corrupt-backup' -o -name 'state.db.malformed-backup-*' -o -name 'state.recovered-*.sql' \) 2>/dev/null
echo "count: $(find "$H/.hermes/profiles" \( -name 'state.db.corrupted-*' -o -name 'state.db.corrupt-backup' -o -name 'state.db.malformed-backup-*' -o -name 'state.recovered-*.sql' \) 2>/dev/null | wc -l)"
echo

echo "### orphaned git temp pack files"
find "$H/repos" "$H/worktrees" -maxdepth 4 -name 'tmp_pack_*' -type f 2>/dev/null
echo "(count: $(find "$H/repos" "$H/worktrees" -maxdepth 4 -name 'tmp_pack_*' -type f 2>/dev/null | wc -l))"
echo

echo "### stale git index.lock (>60 min old)"
find "$H/repos" "$H/worktrees" -maxdepth 4 -name 'index.lock' -type f -mmin +60 2>/dev/null
echo

echo "### docker"
echo "-- dangling volumes:"; docker volume ls -f dangling=true -q 2>&1
echo "-- all volumes:"; docker volume ls 2>&1
echo "-- system df:"; docker system df 2>&1
echo

echo "### Rust target/ dirs >= 1 GiB"
for d in "$H"/repos/*/target "$H"/worktrees/*/target; do
  if [ -d "$d" ]; then
    s=$(du -sb "$d" 2>/dev/null | cut -f1)
    if [ "${s:-0}" -ge 1073741824 ]; then printf '%14s  %s\n' "$s" "$d"; fi
  fi
done
echo "(scan complete)"
echo

echo "### containers + gateway health"
docker ps --format '{{.Names}}\t{{.Status}}' 2>&1
systemctl --user is-active hermes-gateway.service 2>&1
echo

echo "### tmpfs /tmp (RAM-backed: NOT rootfs reclaim)"
df -B1 /tmp | tail -1
echo "PROBE-DONE"
