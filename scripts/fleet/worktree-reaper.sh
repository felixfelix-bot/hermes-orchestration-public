#!/usr/bin/env bash
# worktree-reaper.sh — safely prune MERGED git worktrees (and their local branches).
#
# WHY: per-task worktrees are created under a repo and never reaped, so they
# accumulate (measured 2026-10-05: 108 linked worktrees in hermes-orchestration).
#
# SAFETY: this only removes a worktree when ALL of the following hold:
#   * its HEAD is an ancestor of the default branch (fully merged), AND
#   * it has no dirty tracked files, AND
#   * it has no untracked source files (build dirs are ignored), AND
#   * it is not locked (`git worktree lock`), AND
#   * no running process has its CWD inside it, AND
#   * the worktree directory is older than --max-age-days (default 30).
# It NEVER removes a worktree that has any unique/unmerged commit — those are
# reported instead so the work is landed or PR'd by a human.
#
# Default is DRY-RUN. Passing --apply is required to remove anything.
# --archive-untracked tars untracked source files to --archive-dir before the
# removal; without it, a worktree with untracked source is skipped.
#
# Usage:
#   worktree-reaper.sh [--dry-run] [--apply] [--max-age-days N]
#                      [--archive-untracked] [--archive-dir DIR]
#                      [--repo <path>] [<repo>...]
#   default repos: ~/hermes-orchestration plus every git checkout in ~/repos/*
set -uo pipefail
export LC_ALL=C LANG=C

DRY=1
MAX_AGE_DAYS=30
ARCHIVE_UNTRACKED=0
ARCHIVE_DIR="${WORKTREE_ARCHIVE_DIR:-$HOME/reports/worktree-salvage}"
REPOS=()
EXPLICIT_REPO=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --apply) DRY=0; shift ;;
    --max-age-days) MAX_AGE_DAYS="$2"; shift 2 ;;
    --archive-untracked) ARCHIVE_UNTRACKED=1; shift ;;
    --archive-dir) ARCHIVE_DIR="$2"; shift 2 ;;
    --repo) REPOS+=("$2"); EXPLICIT_REPO=1; shift 2 ;;
    *) REPOS+=("$1"); EXPLICIT_REPO=1; shift ;;
  esac
done
if [ "${#REPOS[@]}" -eq 0 ]; then
  REPOS=("$HOME/hermes-orchestration")
  # Per-repo worktrees also accumulate under ~/repos/<repo>; include every git
  # checkout there so one scheduled run covers the whole disk.
  for _d in "$HOME"/repos/*; do
    [ -d "$_d/.git" ] && REPOS+=("$_d")
  done
fi
: "${EXPLICIT_REPO:=0}"

BUILD_DIR_RE='(^|/)(node_modules|target|\.pio|\.venv|__pycache__)/'

snapshot_cwds() {
  local pp t
  for pp in /proc/[0-9]*; do
    t=$(readlink "$pp/cwd" 2>/dev/null) || continue
    printf '%s\n' "$t"
  done
}

untracked_source() {
  local p="$1"
  git -C "$p" ls-files --others --exclude-standard 2>/dev/null \
    | grep -vE "$BUILD_DIR_RE" || true
}

archive_untracked() {
  local p="$1"
  local name dest list
  name=$(basename "$p")
  dest="$ARCHIVE_DIR/${name}-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$dest" || return 1
  list=$(mktemp) || return 1
  git -C "$p" ls-files --others --exclude-standard -z 2>/dev/null \
    | while IFS= read -r -d '' f; do
        case "$f" in
          node_modules/*|target/*|.pio/*|.venv/*|__pycache__/*) continue ;;
        esac
        printf '%s\0' "$f"
      done > "$list"
  if [ ! -s "$list" ]; then
    rm -f "$list"
    return 0
  fi
  if ! tar -C "$p" --null -T "$list" -czf "$dest/untracked.tar.gz" 2>/dev/null; then
    rm -f "$list"
    return 1
  fi
  if ! tar -tzf "$dest/untracked.tar.gz" >/dev/null 2>&1; then
    rm -f "$list"
    return 1
  fi
  rm -f "$list"
  echo "ARCHIVED-UNTRACKED ${p} -> ${dest}/untracked.tar.gz"
  return 0
}

reap_repo() {
  local R="$1" main base
  [ -d "$R/.git" ] || { echo "skip (no git): $R"; return; }
  main=$(git -C "$R" rev-parse --show-toplevel 2>/dev/null) || return
  base=$(git -C "$R" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's@^origin/@@')
  [ -n "$base" ] || base=master
  git -C "$R" rev-parse --verify -q "$base" >/dev/null || base=master

  local cwds; cwds=$(snapshot_cwds)
  local removed=0 skipped=0 outstanding=0 archived=0
  local p="" b=""

  while IFS= read -r line; do
    case "$line" in
      worktree\ *) p=${line#worktree } ;;
      branch\ *)   b=${line#branch }; b=${b#refs/heads/} ;;
      detached)    b="" ;;
      "") [ -n "$p" ] || { p=""; continue; }
          if [ "$p" = "$main" ]; then p=""; b=""; continue; fi
          if ! git -C "$p" rev-parse --git-dir >/dev/null 2>&1; then p=""; b=""; continue; fi
          # merged into base?
          if ! git -C "$p" merge-base --is-ancestor HEAD "$base" 2>/dev/null; then
            outstanding=$((outstanding+1)); p=""; b=""; continue
          fi
          # TTL: give a merged worktree time to be inspected before pruning.
          local now mt age_d
          now=$(date +%s)
          mt=$(stat -c %Y "$p" 2>/dev/null || echo "$now")
          age_d=$(( (now - mt) / 86400 ))
          if [ "$age_d" -lt "$MAX_AGE_DAYS" ]; then
            skipped=$((skipped+1)); p=""; b=""; continue
          fi
          local tracked untracked inuse lk
          tracked=$(git -C "$p" status --porcelain --untracked-files=no 2>/dev/null \
                    | grep -vE "$BUILD_DIR_RE" | wc -l)
          untracked=$(untracked_source "$p" | wc -l)
          if [ "$tracked" != "0" ]; then
            echo "SKIP-DIRTY ${b:-detached}  $p"
            skipped=$((skipped+1)); p=""; b=""; continue
          fi
          if [ "$untracked" != "0" ]; then
            if [ "$ARCHIVE_UNTRACKED" = "1" ]; then
              if archive_untracked "$p"; then
                archived=$((archived+1))
              else
                echo "SKIP-ARCHIVE-FAIL ${b:-detached}  $p"
                skipped=$((skipped+1)); p=""; b=""; continue
              fi
            else
              echo "SKIP-UNTRACKED ${b:-detached}  $p"
              skipped=$((skipped+1)); p=""; b=""; continue
            fi
          fi
          inuse=$(printf '%s\n' "$cwds" | grep -c "^$p")
          lk=$(git -C "$R" worktree list --porcelain | awk -v P="$p" 'BEGIN{f=0} $0=="worktree "P{f=1;next} f&&/^locked/{print "L";exit} f&&/^$/{exit}')
          if [ "$inuse" = "0" ] && [ -z "$lk" ]; then
            if [ "$DRY" = "1" ]; then
              echo "WOULD-PRUNE ${b:-detached}  $p"
            elif git -C "$R" worktree remove --force "$p" 2>/dev/null; then
              [ -n "$b" ] && git -C "$R" branch -d "$b" >/dev/null 2>&1 || true
              echo "pruned ${b:-detached}  $p"
              removed=$((removed+1))
            else
              echo "FAILED ${b:-detached}  $p"; skipped=$((skipped+1))
            fi
          else
            skipped=$((skipped+1))
          fi
          p=""; b=""
          ;;
    esac
  done < <(git -C "$R" worktree list --porcelain)

  # Pruning metadata is a mutation; do it only on an explicit --apply.
  if [ "$DRY" = "0" ]; then git -C "$R" worktree prune; fi
  echo "worktree-reaper: $R base=$base pruned=$removed skipped=$skipped outstanding=$outstanding archived=$archived"
}

# --- router single-source guard (same job, cheap) --------------------------
# Router code must live ONLY in scripts/engine/. Report stray copies that are
# not worktrees, git objects, backups, or vendored mirrors.
router_guard() {
  local R="$1"
  git -C "$R" ls-files 2>/dev/null \
    | grep -E '(^|/)(zai_proxy|flat_router)\.py$' \
    | grep -vE '^scripts/engine/' \
    | grep -vE '^(tests?|docs|backups|vendor)/' \
    | sed 's/^/router-single-source: stray copy → /'
}

# Committed node_modules makes every worktree report dirty=987 (measured
# 2026-10-05). .gitignore only prevents new adds; alert if any path is tracked.
node_modules_guard() {
  local R="$1"
  git -C "$R" ls-files 2>/dev/null | grep -E '(^|/)node_modules/' \
    | sed 's/^/node-modules-tracked: /' | head -5
  local n
  n=$(git -C "$R" ls-files 2>/dev/null | grep -cE '(^|/)node_modules/')
  # NOTE: an `if` (never a bare `[ ... ] && echo`). A false `[ ... ]` test
  # returns status 1, and this function is the LAST call in the per-repo loop —
  # so a bare test here made the whole script exit 1 on any repo without
  # committed node_modules (2026-10-10: recorded as `failed` every run, and
  # cron-failure-breaker pauses a job after 2 strikes, silently stopping reaping).
  if [ "${n:-0}" -gt 0 ]; then
    echo "node-modules-tracked: $n paths tracked (run: git rm -r --cached <path>)"
  fi
}

for R in "${REPOS[@]}"; do
  reap_repo "$R"
  router_guard "$R"
  node_modules_guard "$R"
done

# Findings are REPORTED on stdout (this is a no_agent cron: stdout is the
# message). Exit 0 for a completed run; only a genuine crash of this script may
# exit non-zero.
exit 0
