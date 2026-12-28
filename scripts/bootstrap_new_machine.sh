#!/usr/bin/env bash
# =============================================================================
# bootstrap_new_machine.sh — Reproducible Hermes setup from a fresh checkout.
#
# Brings a new (or existing) machine to a known-good Hermes state using the
# hermes-orchestration repo as the single source of truth:
#
#   1. Ensure ~/hermes-orchestration is cloned & up to date   (clone/pull)
#   2. Restore live state files from repo state/              (state_sync.py --restore)
#   3. Apply ansible roles (scripts, systemd units, profiles) (ansible-playbook)
#   4. Collect .env secrets interactively                     (never placeholdered)
#   5. Verify symlinks / services / cron jobs                 (post-checks)
#   6. Print a setup summary                                  (report)
#
# The script is IDEMPOTENT: safe to re-run any number of times. Each phase is
# guarded so a second run only reconciles what changed.
#
# Usage:
#   ./scripts/bootstrap_new_machine.sh                # full bootstrap
#   ./scripts/bootstrap_new_machine.sh --dry-run      # validate paths, change nothing
#   ./scripts/bootstrap_new_machine.sh --skip-restore # skip state_sync.py --restore
#   ./scripts/bootstrap_new_machine.sh --skip-ansible # skip ansible-playbook
#   ./scripts/bootstrap_new_machine.sh --skip-env     # skip interactive .env prompt
#   ./scripts/bootstrap_new_machine.sh --help
#
# Canonical flow for a brand-new machine:
#   git clone <hermes-orchestration-url> ~/hermes-orchestration
#   cd ~/hermes-orchestration
#   ./scripts/bootstrap_new_machine.sh
#
# Exit codes:
#   0  success (or dry-run completed)
#   1  generic failure
#   2  missing hard dependency (git/python3/ansible) — install and re-run
#   3  a downstream artifact (state_sync.py / playbook) is missing because the
#      dependency tasks that build them have not been merged into this branch.
#      See docs/PLAN-state-sync-architecture.md (Tasks 1 & 2).
# =============================================================================

set -Eeuo pipefail
shopt -s inherit_errexit 2>/dev/null || true

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Where the canonical install lives. Override with HERMES_REPO_DIR for testing.
CANONICAL_REPO_DIR="${HERMES_REPO_DIR:-$HOME/hermes-orchestration}"

# Live target directories (kept in sync with playbook.yml vars + ansible roles).
HERMES_HOME="$HOME/.hermes"
BOT_DIR="$HERMES_HOME/bot"
OP_SCRIPTS_DIR="$HOME/scripts"
MANAGER_PROFILE="$HERMES_HOME/profiles/manager"
WORKER_PROFILE="$HERMES_HOME/profiles/worker-base"
SYSTEMD_USER_DIR="$HOME/.config/systemd/user"

# state_sync.py lives at scripts/sync/state_sync.py (Task 1 deliverable).
STATE_SYNC_REL="scripts/sync/state_sync.py"

# The sanitized config is produced by state_sync.py SYNC mode: it templates
# every secret as {{SECRET:VAR_NAME}}. We derive the .env prompt list from it so
# the bootstrap stays in sync with whatever the repo actually needs.
SANITIZED_CONFIG_REL="state/manager/config.sanitized.yaml"

# Fallback env keys when no sanitized config is present yet (early bootstrap).
# All optional — the user may skip any of them by pressing Enter.
DEFAULT_ENV_KEYS=(
  "ZAI_API_KEY"
  "PPQ_API_KEY"
  "OPENROUTER_API_KEY"
)

# Flags parsed from argv.
DRY_RUN=0
SKIP_RESTORE=0
SKIP_ANSIBLE=0
SKIP_ENV=0

# Counters for the final summary.
declare -a SUMMARY=()

# --------------------------------------------------------------------------- #
# Logging helpers
# --------------------------------------------------------------------------- #

if [[ -t 1 ]]; then
  C_RESET=$'\033[0m'; C_BOLD=$'\033[1m'; C_DIM=$'\033[2m'
  C_RED=$'\033[31m';  C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_BLUE=$'\033[34m'
else
  C_RESET=""; C_BOLD=""; C_DIM=""
  C_RED=""; C_GREEN=""; C_YELLOW=""; C_BLUE=""
fi

log()     { printf '%s==>%s %s\n'  "${C_BOLD}${C_BLUE}" "${C_RESET}" "$*"; }
ok()      { printf '%s✓%s %s\n'    "${C_GREEN}"          "${C_RESET}" "$*"; }
warn()    { printf '%s!%s %s\n'    "${C_YELLOW}"         "${C_RESET}" "$*" >&2; }
die()     { printf '%s✗%s %s\n'    "${C_RED}"            "${C_RESET}" "$*" >&2; exit 1; }
section() { printf '\n%s── %s ──%s\n' "${C_DIM}" "$*" "${C_RESET}"; }

# Record a summary line (kept for the final report).
note() { SUMMARY+=("$1"); }

# Error trap: prints the failing command + line for fast diagnosis.
on_error() {
  local exit_code=$? line=${BASH_LINENO[0]}
  echo "${C_RED}✗ bootstrap failed at line ${line} (exit ${exit_code})${C_RESET}" >&2
  echo "    command: ${BASH_COMMAND}" >&2
}
trap on_error ERR

# --------------------------------------------------------------------------- #
# Dry-run aware command runner.
#
#   run <label> <cmd...>      executes cmd (unless DRY_RUN), prefixing the label
#   run_dry_echo <label>      in dry-run, prints "[dry-run] would: label"
# --------------------------------------------------------------------------- #

run() {
  local label="$1"; shift
  if (( DRY_RUN )); then
    printf '%s[dry-run]%s would run: %s\n' "${C_DIM}" "${C_RESET}" "$label"
    return 0
  fi
  log "$label"
  "$@"
}

# Print a phase-completion line that is accurate under --dry-run (does not claim
# a mutation happened when nothing was changed).
phase_ok() {
  if (( DRY_RUN )); then ok "[dry-run] would complete: $*"
  else ok "$*"; fi
}

# --------------------------------------------------------------------------- #
# Argument parsing
# --------------------------------------------------------------------------- #

usage() {
  # Print the leading comment block (every '#' line after the shebang, up to the
  # first non-comment line). Strips the '# ' prefix for readability.
  awk 'NR==1{next} /^#/{sub(/^#[ ]?/,""); print; next} {exit}' "$0"
  exit 0
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dry-run)      DRY_RUN=1 ;;
      --skip-restore) SKIP_RESTORE=1 ;;
      --skip-ansible) SKIP_ANSIBLE=1 ;;
      --skip-env)     SKIP_ENV=1 ;;
      -h|--help)      usage ;;
      *) die "unknown argument: $1 (try --help)" ;;
    esac
    shift
  done
}

# --------------------------------------------------------------------------- #
# Repo resolution (Requirement 1: clone / ensure up to date)
# --------------------------------------------------------------------------- #

# Find the repo root by walking up from this script until playbook.yml is found.
resolve_repo_dir() {
  local d
  d="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  while [[ "$d" != "/" ]]; do
    if [[ -f "$d/playbook.yml" ]]; then printf '%s' "$d"; return 0; fi
    d="$(dirname "$d")"
  done
  die "could not locate repo root (no playbook.yml above ${BASH_SOURCE[0]})"
}

# Ensure ~/hermes-orchestration exists and is current. Idempotent.
#
# Cases handled:
#  (a) We are already running from CANONICAL_REPO_DIR -> just `git pull`.
#  (b) CANONICAL_REPO_DIR exists elsewhere                  -> use it, pull.
#  (c) Canonical dir missing, current repo has a remote     -> clone into it.
ensure_repo() {
  section "1/6  Repository: ensure ${CANONICAL_REPO_DIR}"
  local cur_repo
  cur_repo="$(resolve_repo_dir)"

  if [[ "$cur_repo" == "$CANONICAL_REPO_DIR" ]]; then
    # (a) already in place — keep it current.
    if git -C "$cur_repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
      run "update existing checkout (git pull --ff-only)" \
        git -C "$cur_repo" pull --ff-only
      phase_ok "checkout up to date: $cur_repo"
    else
      phase_ok "working tree present (not a git checkout): $cur_repo"
    fi
    REPO_DIR="$cur_repo"
    note "repo: $REPO_DIR (in place)"
    return
  fi

  if [[ -d "$CANONICAL_REPO_DIR/.git" ]]; then
    # (b) canonical checkout exists elsewhere — update & adopt it.
    run "update canonical checkout (git pull --ff-only)" \
      git -C "$CANONICAL_REPO_DIR" pull --ff-only
    ok "canonical checkout updated: $CANONICAL_REPO_DIR"
    REPO_DIR="$CANONICAL_REPO_DIR"
    note "repo: $REPO_DIR (canonical, updated)"
    return
  fi

  # (c) canonical dir absent — clone from the current repo's origin.
  local remote=""
  if git -C "$cur_repo" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    remote="$(git -C "$cur_repo" config --get remote.origin.url || true)"
  fi
  if [[ -z "$remote" ]]; then
    # No remote to clone from: fall back to the current dir. This happens when
    # the repo is a local-only copy. We still proceed from where we are.
    warn "no git remote and no ${CANONICAL_REPO_DIR}; using current location: ${cur_repo}"
    REPO_DIR="$cur_repo"
    note "repo: $REPO_DIR (no remote; using in-place copy)"
    return
  fi
  run "clone ${remote} -> ${CANONICAL_REPO_DIR}" \
    git clone "$remote" "$CANONICAL_REPO_DIR"
  ok "cloned to canonical location: $CANONICAL_REPO_DIR"
  REPO_DIR="$CANONICAL_REPO_DIR"
  note "repo: $REPO_DIR (freshly cloned)"
}

# --------------------------------------------------------------------------- #
# Requirement 2: state_sync.py --restore
# --------------------------------------------------------------------------- #

restore_state() {
  section "2/6  Restore state files (state_sync.py --restore)"
  local sync_tool="$REPO_DIR/$STATE_SYNC_REL"

  if (( SKIP_RESTORE )); then
    warn "restore skipped (--skip-restore)"
    note "restore: SKIPPED (--skip-restore)"
    return
  fi

  if [[ ! -f "$sync_tool" ]]; then
    # Expected until Task 1 (t_7e4bea23) is merged into this branch.
    warn "state_sync.py not found at $sync_tool"
    warn "  -> dependency Task 1 (state_sync.py) not merged yet."
    warn "     Skipping restore. Re-run after merging feat/state-sync-tool."
    note "restore: SKIPPED (state_sync.py absent — Task 1 not merged)"
    if (( DRY_RUN )); then ok "[dry-run] restore would be skipped (no state_sync.py)"; fi
    return
  fi

  run "restore live state from repo (state_sync.py --restore)" \
    python3 "$sync_tool" --restore
  ok "state files restored to live paths"
  note "restore: done (state_sync.py --restore)"
}

# --------------------------------------------------------------------------- #
# Requirement 3: ansible-playbook
# --------------------------------------------------------------------------- #

apply_ansible() {
  section "3/6  Apply ansible roles (ansible-playbook playbook.yml)"

  if (( SKIP_ANSIBLE )); then
    warn "ansible skipped (--skip-ansible)"
    note "ansible: SKIPPED (--skip-ansible)"
    return
  fi

  if ! command -v ansible-playbook >/dev/null 2>&1; then
    warn "ansible-playbook not installed."
    warn "  -> install with:  pipx install ansible  (or:  sudo apt install ansible)"
    warn "     then re-run:   ./scripts/bootstrap_new_machine.sh --skip-restore"
    note "ansible: SKIPPED (ansible-playbook not installed)"
    if (( DRY_RUN )); then ok "[dry-run] ansible would be skipped (not installed)"; fi
    return
  fi

  if [[ ! -f "$REPO_DIR/playbook.yml" ]]; then
    warn "playbook.yml not found in $REPO_DIR — nothing to apply"
    note "ansible: SKIPPED (no playbook.yml)"
    return
  fi

  # Ansible reads playbook_dir relative to the playbook file, so cwd matters.
  run "apply all roles (idempotent)" \
    bash -c "cd '$REPO_DIR' && ansible-playbook -i inventory.ini playbook.yml"
  phase_ok "ansible roles applied"
  note "ansible: done (playbook.yml applied)"
}

# --------------------------------------------------------------------------- #
# Requirement 4: interactive .env (no placeholders)
# --------------------------------------------------------------------------- #

# Derive the list of secret keys to prompt for. Prefer the {{SECRET:name}}
# placeholders written by state_sync.py into config.sanitized.yaml (the
# authoritative list of what this repo needs). Fall back to DEFAULT_ENV_KEYS.
env_key_list() {
  local sanitized="$REPO_DIR/$SANITIZED_CONFIG_REL"
  if [[ -f "$sanitized" ]]; then
    # grep -oE extracts VAR_NAME from every {{SECRET:VAR_NAME}} token, dedupes,
    # and preserves definition order.
    local keys
    keys="$(grep -oE '\{\{SECRET:[A-Za-z_][A-Za-z0-9_]*\}\}' "$sanitized" \
            | sed -E 's/\{\{SECRET:([A-Za-z0-9_]+)\}\}/\1/' | awk '!seen[$0]++')"
    if [[ -n "$keys" ]]; then printf '%s' "$keys"; return; fi
    warn "config.sanitized.yaml present but has no {{SECRET:...}} tokens; using defaults"
  fi
  printf '%s\n' "${DEFAULT_ENV_KEYS[@]}"
}

# Prompt for one secret value. Reads from the tty so it works even when stdin is
# piped. Returns the trimmed value on stdout (may be empty).
prompt_secret() {
  local key="$1" existing=""
  # Show a masked hint of any existing value (length only, never the secret).
  if [[ -f "$ENV_FILE" ]] && grep -qE "^${key}=" "$ENV_FILE"; then
    local val
    val="$(grep -E "^${key}=" "$ENV_FILE" | head -1 | sed -E "s/^${key}=//")"
    if [[ -n "$val" ]]; then existing=" (current: ${#val} chars — Enter to keep)"; fi
  fi
  local reply
  if [[ -t 0 ]]; then
    read -r -p "  ${key}${existing}: " reply
  else
    # Non-interactive (piped/CI): read a line or default to empty (skip).
    read -r reply || reply=""
  fi
  printf '%s' "${reply#"${reply%%[![:space:]]*}"}"   # ltrim
}

collect_env() {
  section "4/6  Collect .env secrets (interactive — no placeholders)"
  ENV_FILE="$MANAGER_PROFILE/.env"
  mkdir -p "$MANAGER_PROFILE"

  if (( SKIP_ENV )); then
    warn ".env collection skipped (--skip-env)"
    note "env: SKIPPED (--skip-env)"
    return
  fi

  local keys; keys="$(env_key_list)"
  if [[ -z "$keys" ]]; then
    warn "no env keys to collect — skipping"
    note "env: SKIPPED (no keys)"
    return
  fi

  if (( DRY_RUN )); then
    ok "[dry-run] would prompt for these keys:"
    while IFS= read -r k; do printf '    • %s\n' "$k"; done <<< "$keys"
    ok "[dry-run] target: $ENV_FILE (mode 0600)"
    note "env: would prompt for $(printf '%s\n' "$keys" | grep -c .) keys -> $ENV_FILE"
    return
  fi

  log "Writing to $ENV_FILE (existing values kept when you press Enter)"
  # Append mode; dedup handled per-key below. Ensure file is mode 0600.
  touch "$ENV_FILE"; chmod 600 "$ENV_FILE"

  local collected=0 skipped=0
  while IFS= read -r key; do
    [[ -z "$key" ]] && continue
    local val; val="$(prompt_secret "$key")"
    if [[ -z "$val" ]]; then
      # Keep existing value if present; otherwise skip (no placeholder written).
      if [[ -f "$ENV_FILE" ]] && grep -qE "^${key}=" "$ENV_FILE"; then
        ok "kept existing $key"
      else
        warn "skipped $key (empty) — set it later in $ENV_FILE"
      fi
      skipped=$((skipped+1))
      continue
    fi
    # Replace existing line or append new.
    if grep -qE "^${key}=" "$ENV_FILE"; then
      # In-place replace with a temporary file (safe under set -e).
      local tmp; tmp="$(mktemp)"
      awk -v k="$key" -v v="$val" 'BEGIN{FS=OFS="="} $1==k{$0=k"="v} {print}' \
        "$ENV_FILE" > "$tmp" && mv "$tmp" "$ENV_FILE"
      chmod 600 "$ENV_FILE"
    else
      printf '%s=%s\n' "$key" "$val" >> "$ENV_FILE"
    fi
    ok "set $key"
    collected=$((collected+1))
  done <<< "$keys"

  chmod 600 "$ENV_FILE"
  note "env: ${collected} set, ${skipped} kept/skipped -> $ENV_FILE"
}

# --------------------------------------------------------------------------- #
# Requirement 5: verify symlinks / services / cron
# --------------------------------------------------------------------------- #

verify() {
  section "5/6  Verify symlinks, services, cron jobs"
  local problems=0

  check_dir() {
    local label="$1" path="$2"
    if [[ -d "$path" ]]; then ok "dir  ${label}: ${path}"
    else warn "MISSING dir  ${label}: ${path}"; problems=$((problems+1)); fi
  }
  check_file() {
    local label="$1" path="$2"
    if [[ -f "$path" ]]; then ok "file ${label}: ${path}"
    else warn "MISSING file ${label}: ${path}"; problems=$((problems+1)); fi
  }

  # Directories ansible/bootstrap should have created.
  check_dir "bot"       "$BOT_DIR"
  check_dir "scripts"   "$OP_SCRIPTS_DIR"
  check_dir "manager"   "$MANAGER_PROFILE"
  check_dir "worker"    "$WORKER_PROFILE"
  check_dir "systemd"   "$SYSTEMD_USER_DIR"

  # Profile state files (restored by state_sync / ansible role 23).
  check_file "manager SOUL.md"     "$MANAGER_PROFILE/SOUL.md"
  check_file "manager profile.yaml" "$MANAGER_PROFILE/profile.yaml"

  # Systemd units shipped in repo systemd/ — verify each is installed in user dir.
  local unit_count=0 unit_missing=0
  if [[ -d "$REPO_DIR/systemd" ]]; then
    while IFS= read -r -d '' unit; do
      unit_count=$((unit_count+1))
      local name; name="$(basename "$unit")"
      if [[ -e "$SYSTEMD_USER_DIR/$name" ]]; then
        ok "unit ${name}: installed"
      else
        warn "unit ${name}: NOT in $SYSTEMD_USER_DIR"
        unit_missing=$((unit_missing+1))
        problems=$((problems+1))
      fi
    done < <(find "$REPO_DIR/systemd" -maxdepth 1 -type f -print0)
  fi

  # Are the units actually loaded by systemd? (Best-effort; systemd may be absent.)
  if (( DRY_RUN )); then
    ok "[dry-run] would check: systemctl --user list-units, list-timers, crontab -l"
  else
    if command -v systemctl >/dev/null 2>&1 && systemctl --user >/dev/null 2>&1; then
      log "systemd user services:"
      systemctl --user list-units 'hermes-*' --no-legend --no-pager 2>/dev/null \
        | awk '{ printf "    %s %s\n", $1, $4 }' || true
      log "systemd user timers:"
      systemctl --user list-timers 'hermes-*' --no-legend --no-pager 2>/dev/null \
        | awk '{ printf "    %s\n", $1 }' || true
    else
      warn "systemctl --user not available; cannot verify loaded services"
    fi

    # Cron jobs (H Hermes cron + system crontab).
    if command -v hermes >/dev/null 2>&1; then
      log "hermes cron jobs:"
      if hermes cron list >/dev/null 2>&1; then
        hermes cron list 2>/dev/null | grep -E 'Name:|Schedule:' | sed 's/^/    /' || true
      else
        warn "hermes cron list failed (gateway may be down)"
      fi
    else
      warn "hermes CLI not on PATH; cannot list cron jobs"
    fi
    if command -v crontab >/dev/null 2>&1 && crontab -l >/dev/null 2>&1; then
      log "system crontab entries: $(crontab -l 2>/dev/null | grep -cvE '^\s*#|^\s*$')"
    fi
  fi

  if (( unit_missing > 0 )); then
    warn "${unit_missing}/${unit_count} systemd units not installed — run ansible (phase 3) to install them"
  fi
  note "verify: ${problems} problem(s) found"
}

# --------------------------------------------------------------------------- #
# Requirement 6: summary
# --------------------------------------------------------------------------- #

summary() {
  section "6/6  Summary"
  if (( ${#SUMMARY[@]} == 0 )); then printf '  (nothing recorded)\n'; return; fi
  for line in "${SUMMARY[@]}"; do printf '  • %s\n' "$line"; done
  if (( DRY_RUN )); then
    printf '\n%s[dry-run] no changes were made.%s\n' "${C_YELLOW}" "${C_RESET}"
  else
    printf '\n%sBootstrap complete.%s\n' "${C_GREEN}${C_BOLD}" "${C_RESET}"
  fi
}

# --------------------------------------------------------------------------- #
# Preflight: hard dependencies the script itself needs to run for real.
# --------------------------------------------------------------------------- #

preflight() {
  section "Preflight"
  local missing=0
  for bin in git python3; do
    if command -v "$bin" >/dev/null 2>&1; then ok "found $bin"
    else warn "missing $bin"; missing=$((missing+1)); fi
  done
  # ansible-playbook is only required for phase 3; checked there too.
  if (( missing > 0 )); then
    die "install missing dependencies (git, python3) and re-run" 2
  fi
  if (( DRY_RUN )); then ok "[dry-run] validation mode — no mutations will occur"; fi
}

# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

main() {
  parse_args "$@"
  echo "${C_BOLD}hermes-orchestration :: bootstrap_new_machine.sh${C_RESET}"
  if (( DRY_RUN )); then echo "(dry-run mode)"; fi
  preflight
  ensure_repo
  restore_state
  apply_ansible
  collect_env
  verify
  summary
}

main "$@"
