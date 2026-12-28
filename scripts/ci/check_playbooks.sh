#!/usr/bin/env bash
# check_playbooks.sh — pre-merge playbook check gate (D-143).
#
# WHY (D-143, 2026-09-27): three separate latent blockers lived in
# playbook-governance.yml and each was found only when someone ran a deploy —
# because scripts/deploy.sh enforces a mandatory `ansible-playbook --check`
# pre-flight, a single broken task aborts the WHOLE playbook and blocks every
# governance change behind it (for days).  `ansible-playbook --syntax-check`
# cannot see any of them:
#   * `src: "{{ item }}"` over a product() pair-loop (loop-item shape at runtime)
#   * a 404 in a get_url URL (syntax-check never resolves module arguments)
#   * retries/delay passed INSIDE a module's args instead of as task keywords
#     ("Unsupported parameters for (get_url) module: delay, retries")
# This gate runs ansible's OWN validation — the same `--check` the deploy runs —
# at merge time, scoped so it stays bounded.
#
# Usage:
#   scripts/ci/check_playbooks.sh [--roles <comma-list>] [--limit HOST]
#                                 [--playbooks <comma-list>] [--repo DIR]
#                                 [--extra-vars STR] [--max-seconds N]
#                                 [--cron] [--quiet]
#
#   default            syntax-check every *.yml playbook at the repo root
#                      (bounded: ~10s over all 24 playbooks)
#   --roles a,b        generate a temporary mini-playbook that applies ONLY roles
#                      a,b to `--limit HOST` with `--check` — the merge-time path
#                      for a changed role (bounded by the role; ~2m for the
#                      heaviest, role 46-cron-dispatcher)
#   --full             additionally run the full `--check` of
#                      playbook-governance.yml on --limit HOST.  MEASURED
#                      UNBOUNDED for merge time: 25/25 syntax-checks finish in
#                      ~10s but the full governance --check did not complete
#                      within the 480s budget on CobradorWave (2026-09-27). Use
#                      it ONLY with a large --max-seconds, e.g. the nightly cron
#                      (--full --max-seconds 1800).
#   --extra-vars S     extra ansible vars (JSON form, e.g. '{"x":true}')
#   --cron             anomaly-monitor mode: NOTHING on stdout when all checks
#                      pass (pure-silence watchdog); a concise report on failure
#
# Exit: 0 = all checks passed; 1 = at least one failed.
# In normal mode the final line is machine-readable gate evidence:
#   `playbook_check: pass`  /  `playbook_check: fail`
# (plus a `PASS:`/`FAIL:` line so scripts/ci/run_gate.sh counts a real signal,
#  never VOID, and never captures tail's exit status.)
#
# Env overrides (tests / break-glass):
#   CHECK_PLAYBOOKS_REPO          repo root                (default: script's repo)
#   ANSIBLE_PLAYBOOK_BIN          ansible-playbook binary  (default: ansible-playbook)
#   CHECK_PLAYBOOKS_MAX_SECONDS   wall-clock budget        (default: 480 = 8 min)
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${CHECK_PLAYBOOKS_REPO:-$(cd "$HERE/../.." && pwd)}"
PLAYBOOK_BIN="${ANSIBLE_PLAYBOOK_BIN:-ansible-playbook}"
LIMIT="node-a"
ROLES=""
PLAYBOOKS_CSV=""
EXTRA_VARS=""
MAX_SECONDS="${CHECK_PLAYBOOKS_MAX_SECONDS:-480}"
QUIET=0
CRON=0
FULL=0

die() { echo "check_playbooks: ERROR: $*" >&2; exit 2; }

while [ $# -gt 0 ]; do
  case "$1" in
    --roles)       ROLES="$2"; shift 2 ;;
    --limit)       LIMIT="$2"; shift 2 ;;
    --playbooks)   PLAYBOOKS_CSV="$2"; shift 2 ;;
    --repo)        REPO_ROOT="$2"; shift 2 ;;
    --extra-vars)  EXTRA_VARS="$2"; shift 2 ;;
    --max-seconds) MAX_SECONDS="$2"; shift 2 ;;
    --full)        FULL=1; shift ;;
    --cron)        CRON=1; QUIET=1; shift ;;
    --quiet)       QUIET=1; shift ;;
    -h|--help)     sed -n '2,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)            die "unknown flag: $1" ;;
    *)             die "unexpected argument: $1 (playbooks go through --playbooks)" ;;
  esac
done

[ -f "$REPO_ROOT/inventory.ini" ] || die "not an orchestration repo (no inventory.ini): $REPO_ROOT"
command -v "$PLAYBOOK_BIN" >/dev/null 2>&1 || die "ansible-playbook not found: $PLAYBOOK_BIN"

DEADLINE=$(( $(date +%s) + MAX_SECONDS ))
TMPDIR_RUN="$(mktemp -d)"; TMP_MINI=""
cleanup() { rm -rf "$TMPDIR_RUN"; [ -n "$TMP_MINI" ] && rm -f "$TMP_MINI"; }
trap cleanup EXIT

FAILED=0
STEPS=0

# run_step <label> <cmd...> — honest rc (never a pipe; never tail's status).
run_step() {
  local label="$1"; shift
  STEPS=$((STEPS + 1))
  local remaining=$(( DEADLINE - $(date +%s) ))
  if [ "$remaining" -le 5 ]; then
    echo "check_playbooks: BUDGET EXCEEDED before '$label' (${MAX_SECONDS}s) — fail closed" >&2
    FAILED=$((FAILED + 1)); return 2
  fi
  local out="$TMPDIR_RUN/step-$STEPS.log"
  [ "$QUIET" -eq 0 ] && echo "check_playbooks: > $label"
  timeout --signal=TERM "$remaining" "$@" >"$out" 2>&1
  local rc=$?
  if [ "$rc" -eq 0 ]; then
    [ "$QUIET" -eq 0 ] && echo "check_playbooks: [ok] $label"
    return 0
  fi
  if [ "$rc" -eq 124 ]; then
    echo "check_playbooks: [RED] $label — timed out after ${remaining}s (budget ${MAX_SECONDS}s)"
    FAILED=$((FAILED + 1)); return 1
  fi
  echo "check_playbooks: [RED] $label — rc=$rc"
  grep -E "fatal:|FAILED!|Unsupported parameters|Could not find or access|does not exist" "$out" \
    | head -5 || true
  [ "$QUIET" -eq 1 ] || tail -n 20 "$out"
  FAILED=$((FAILED + 1)); return 1
}

if [ -n "$ROLES" ]; then
  # ---- scoped fast path: a temporary mini-playbook with ONLY the changed roles --
  mini=".ci-playbook-check-$$.yml"
  TMP_MINI="$REPO_ROOT/$mini"
  {
    echo "---"
    echo "# generated by scripts/ci/check_playbooks.sh — deleted on exit"
    echo "- name: pre-merge scoped role check"
    echo "  hosts: all"
    echo "  gather_facts: false"
    echo "  roles:"
    IFS=',' read -r -a role_arr <<< "$ROLES"
    for r in "${role_arr[@]}"; do
      r="$(echo "$r" | tr -d '[:space:]')"
      [ -n "$r" ] || continue
      [ -d "$REPO_ROOT/roles/$r" ] || die "role not found: roles/$r"
      echo "    - $r"
    done
  } > "$TMP_MINI"

  run_step "scoped --check: roles=[$ROLES] --limit $LIMIT" \
    "$PLAYBOOK_BIN" -i "$REPO_ROOT/inventory.ini" "$TMP_MINI" \
    --check --limit "$LIMIT" -e "repo_dir=$REPO_ROOT" ${EXTRA_VARS:+-e "$EXTRA_VARS"}
else
  # ---- default: syntax-check every root playbook -----------------------------
  if [ -n "$PLAYBOOKS_CSV" ]; then
    IFS=',' read -r -a pb_arr <<< "$PLAYBOOKS_CSV"
  else
    pb_arr=()
    while IFS= read -r f; do
      pb_arr+=("$(basename "$f")")
    done < <(find "$REPO_ROOT" -maxdepth 1 -name '*.yml' -type f | sort)
  fi
  [ "${#pb_arr[@]}" -gt 0 ] || die "no playbooks found at $REPO_ROOT"

  syntax_ok=1
  for pb in "${pb_arr[@]}"; do
    pb="$(echo "$pb" | tr -d '[:space:]')"
    [ -n "$pb" ] || continue
    [ -f "$REPO_ROOT/$pb" ] || { echo "check_playbooks: missing playbook $pb"; syntax_ok=0; continue; }
    run_step "syntax-check $pb" \
      "$PLAYBOOK_BIN" -i "$REPO_ROOT/inventory.ini" "$REPO_ROOT/$pb" --syntax-check || syntax_ok=0
  done

  # ---- optionally one real --check of the governance playbook (--full) -------
  # Not in the default merge-time path: measured unbounded (see the header).
  if [ "$syntax_ok" -eq 1 ] && [ "$FULL" -eq 1 ]; then
    run_step "full --check playbook-governance.yml --limit $LIMIT" \
      "$PLAYBOOK_BIN" -i "$REPO_ROOT/inventory.ini" \
      "$REPO_ROOT/playbook-governance.yml" --check --limit "$LIMIT" \
      -e "repo_dir=$REPO_ROOT" ${EXTRA_VARS:+-e "$EXTRA_VARS"}
  fi
fi

if [ "$FAILED" -eq 0 ]; then
  # --cron is the anomaly-only watchdog mode: pure silence when healthy.
  if [ "$CRON" -eq 0 ]; then
    echo "PASS: check_playbooks ($STEPS step(s), budget ${MAX_SECONDS}s)"
    echo "playbook_check: pass"
  fi
  exit 0
fi
echo "FAIL: check_playbooks ($FAILED/$STEPS step(s) failed)"
echo "playbook_check: fail"
exit 1
