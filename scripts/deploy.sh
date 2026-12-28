#!/usr/bin/env bash
# deploy.sh — repo-first deploy helper (Phase L / ADR-005).
#
# Normal fleet changes deploy origin/master. Explicit --ref supports premerge
# verification from a commit in a DEDICATED clean worktree (never the main
# checkout). The worktree returns to origin/master before releasing the lock.
#
# Usage:
#   scripts/deploy.sh <playbook.yml> [--limit HOST] [--no-check] [--no-fetch]
#                     [--diff] [--print-plan] [--direct] [--force] [--enqueue]
#                     [--ref COMMIT-REF] [--] [extra ansible args]
# --ref is an explicit premerge deploy; restore origin/master on exit.
#
# Guarantees:
#   * deploy source == origin/master unless --ref resolves to a commit
#   * deploy source is clean (hard-fail otherwise)
#   * `--check` runs before apply (abort on failure) unless --no-check
#   * repo_dir is ALWAYS the clean worktree, never the caller's checkout
#
# Concurrency (pr/converge-stampede-guard, 2026-10-12):
#   A second deploy must NEVER run concurrently: every deploy shares ONE worktree
#   (~/worktrees/ho-deploy) that this script resets/cleans mid-run, so two runs
#   tear each other. The old rule was "wait, then run" — which turned N callers
#   into N serial full converges (the deploy stampede). Now:
#     * the single OWNER (CONVERGE_OWNER=1, set by converge_drain.sh) and
#       `--direct` callers wait on the lock, then run;
#     * any other caller that finds the lock held ENQUEUES its request to the
#       converge queue and WAITS for that request's result — so a burst of N
#       callers collapses to ~1 converge;
#     * `--enqueue` enqueues and returns immediately (fire-and-forget);
#     * an IDEMPOTENCE STAMP skips the run when origin/master is unchanged since
#       the last successful apply of this exact (playbook+args) within
#       CONVERGE_STAMP_TTL — pass `--force` to re-run anyway.
#
# Env overrides (tests / break-glass):
#   HERMES_ORCH_REPO   orchestration repo git dir   (default: script's repo)
#   HERMES_DEPLOY_WT   clean deploy worktree path   (default: ~/worktrees/ho-deploy)
#   ANSIBLE_PLAYBOOK_BIN ansible-playbook binary    (default: ansible-playbook)
#   DEPLOY_TIMEOUT_S   per-run ansible wall-clock bound in seconds
#                      (default 1800; 0 disables) — raise for a long deploy
#   DEPLOY_LOCK_WAIT   seconds the OWNER / --direct waits for the lock before
#                      failing (default 1800; 0 = fail immediately).
#   DEPLOY_QUEUE_WAIT  seconds a non-owner waits for its queued request's result
#                      (default: DEPLOY_LOCK_WAIT). 0 = enqueue-only behaviour.
#   CONVERGE_OWNER     1 = this process is the drain's single owner (run, never
#                      enqueue). Set by converge_drain.sh.
#   CONVERGE_QUEUE_DIR converge queue dir (default: ~/.hermes/state/converge-queue)
#   CONVERGE_STAMP_DIR idempotence-stamp dir (default: ~/.hermes/state/converge-stamp)
#   CONVERGE_STAMP_TTL max age in seconds of a stamp that still short-circuits a
#                      run (default 21600 = 6h; 0 disables the short-circuit).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="${HERMES_ORCH_REPO:-$(cd "$HERE/.." && pwd)}"
DEPLOY_WT="${HERMES_DEPLOY_WT:-$HOME/worktrees/ho-deploy}"
PB_BIN="${ANSIBLE_PLAYBOOK_BIN:-ansible-playbook}"
LOCK="${DEPLOY_WT}.lock"

# Verbatim argv, captured before parsing: the converge queue and the
# idempotence stamp both key on the caller's exact request.
ORIG_ARGV=("$@")

CONVERGE_QUEUE_DIR="${CONVERGE_QUEUE_DIR:-$HOME/.hermes/state/converge-queue}"
CONVERGE_RESULTS_DIR="$CONVERGE_QUEUE_DIR/results"
CONVERGE_REQUEST="${CONVERGE_REQUEST:-$HERE/fleet/converge_request.sh}"
CONVERGE_STAMP_DIR="${CONVERGE_STAMP_DIR:-$HOME/.hermes/state/converge-stamp}"
CONVERGE_STAMP_TTL="${CONVERGE_STAMP_TTL:-21600}"

PLAYBOOK=""
LIMIT=()
DO_CHECK=1
DO_FETCH=1
DIFF=0
PRINT_PLAN=0
ALLOW_DIRTY_RUNTIME=0
DIRECT=0
FORCE=0
ENQUEUE=0
EXTRA=()
DEPLOY_REF=origin/master
REF_REQUESTED=0

die() { echo "deploy: ERROR: $*" >&2; exit 1; }
info() { echo "deploy: $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ref)
      [ $# -ge 2 ] && [ -n "$2" ] || die "--ref requires a commit ref"
      case "$2" in -*|*$'\n'*|*$'\r'*) die "invalid --ref: $2" ;; esac
      DEPLOY_REF="$2"; REF_REQUESTED=1; shift 2 ;;
    --limit) LIMIT=(--limit "$2"); shift 2 ;;
    --no-check) DO_CHECK=0; shift ;;
    --no-fetch) DO_FETCH=0; shift ;;
    --diff) DIFF=1; shift ;;
    --print-plan) PRINT_PLAN=1; shift ;;
    --allow-dirty-runtime) ALLOW_DIRTY_RUNTIME=1; shift ;;
    --direct) DIRECT=1; shift ;;
    --force) FORCE=1; shift ;;
    --enqueue) ENQUEUE=1; shift ;;
    --) shift; EXTRA=("$@"); break ;;
    -h|--help)
      sed -n '2,60p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) die "unknown flag: $1" ;;
    *)
      [ -z "$PLAYBOOK" ] || die "only one playbook may be given (got '$PLAYBOOK' and '$1')"
      PLAYBOOK="$1"; shift ;;
  esac
done

[ -n "$PLAYBOOK" ] || die "no playbook given (try --help)"
[ -f "$REPO_ROOT/inventory.ini" ] || die "not an orchestration repo: $REPO_ROOT"
[ -f "$REPO_ROOT/$PLAYBOOK" ] || die "playbook not found in repo: $PLAYBOOK"

# Request signature: the exact (playbook+args) the caller asked for. Shared by
# the converge queue (coalescing) and the idempotence stamp (skip-if-unchanged).
SIG="$(printf '%s\037' "${ORIG_ARGV[@]}" | sha256sum | awk '{print $1}')"

LOCK_WAIT="${DEPLOY_LOCK_WAIT:-1800}"
case "$LOCK_WAIT" in
  ''|*[!0-9]*) die "DEPLOY_LOCK_WAIT must be a non-negative integer of seconds (got '$LOCK_WAIT')" ;;
esac
QUEUE_WAIT="${DEPLOY_QUEUE_WAIT:-$LOCK_WAIT}"
case "$QUEUE_WAIT" in
  ''|*[!0-9]*) die "DEPLOY_QUEUE_WAIT must be a non-negative integer of seconds (got '$QUEUE_WAIT')" ;;
esac

# enqueue_and_wait — a non-owner that cannot take the lock hands its request to
# the single-owner drain and waits for THAT request's result. This is what stops
# a stampede: callers never queue up to each run their own full converge.
enqueue_and_wait() {
  mkdir -p "$CONVERGE_RESULTS_DIR"
  local enq_ts done_file rts rc deadline
  enq_ts="$(date +%s%N)"
  "$CONVERGE_REQUEST" "${ORIG_ARGV[@]}" >/dev/null 2>&1 \
    || die "failed to enqueue converge request (is $CONVERGE_REQUEST present?)"
  info "another converge is in progress — queued this request (sig ${SIG:0:12}); waiting up to ${QUEUE_WAIT}s for the drain"
  done_file="$CONVERGE_RESULTS_DIR/$SIG.done"
  deadline=$(( $(date +%s) + QUEUE_WAIT ))
  while :; do
    if [ -f "$done_file" ]; then
      rts="$(sed -n 's/^ts=//p' "$done_file" 2>/dev/null | head -1)"
      if [ -n "$rts" ] && [ "$rts" -ge "$enq_ts" ] 2>/dev/null; then
        rc="$(sed -n 's/^rc=//p' "$done_file" 2>/dev/null | head -1)"
        [ -f "$CONVERGE_RESULTS_DIR/$SIG.tail" ] && cat "$CONVERGE_RESULTS_DIR/$SIG.tail"
        info "queued converge finished (rc=${rc:-0})"
        return "${rc:-0}"
      fi
    fi
    if [ "$(date +%s)" -ge "$deadline" ]; then
      die "queued converge did not complete within ${QUEUE_WAIT}s (sig ${SIG:0:12}); see ~/.hermes/logs/converge-queue.log"
    fi
    sleep 3
  done
}

# --enqueue: hand off and return immediately (fire-and-forget).
if [ "$ENQUEUE" = 1 ]; then
  mkdir -p "$CONVERGE_RESULTS_DIR"
  "$CONVERGE_REQUEST" "${ORIG_ARGV[@]}" \
    || die "failed to enqueue converge request"
  info "enqueued (fire-and-forget); the drain timer will apply it within ~15s"
  exit 0
fi

mkdir -p "$(dirname "$DEPLOY_WT")"
exec 9>"$LOCK"
# Owner and --direct block on the lock then run (never queue). Everyone else
# takes the lock if free, else enqueues + waits. The lock stays EXCLUSIVE —
# every deploy shares ONE worktree (~/worktrees/ho-deploy) that this script
# resets/cleans mid-run, so two concurrent runs genuinely tear a deploy.
if [ "${CONVERGE_OWNER:-0}" = 1 ] || [ "$DIRECT" = 1 ]; then
  if [ "$LOCK_WAIT" = 0 ]; then
    flock -n 9 || die "another deploy is in progress (lock: $LOCK)"
  else
    _holder="$(fuser "$LOCK" 2>/dev/null | tr -s ' ' | sed 's/^ *//;s/ *$//')"
    flock -w "$LOCK_WAIT" 9 || die "another deploy is in progress after waiting ${LOCK_WAIT}s (lock: $LOCK; holder pid: ${_holder:-unknown})"
  fi
elif ! flock -n 9; then
  enqueue_and_wait || exit $?
  exit 0
fi

if [ "$DO_FETCH" = 1 ]; then
  git -C "$REPO_ROOT" fetch --quiet origin || die "git fetch origin failed"
fi
MASTER_BASE="$(git -C "$REPO_ROOT" rev-parse --verify 'origin/master^{commit}')" \
  || die "cannot resolve origin/master"
BASE="$(git -C "$REPO_ROOT" rev-parse --verify --end-of-options "${DEPLOY_REF}^{commit}")" \
  || die "cannot resolve --ref '$DEPLOY_REF' as a commit"

# --- consolidation gate (2026-10-13) -------------------------------------------
# The deploy source is origin/master. If the local default branch carries commits
# the remote does not, they are UN-CONSOLIDATED work: this deploy would ignore
# them, and the primary-mirror reconciler would later reset them away (the exact
# way this session's fixes were lost). Refuse — push to origin/master first.
# Break-glass: DEPLOY_ALLOW_UNPUSHED=1.
if [ "${DEPLOY_ALLOW_UNPUSHED:-0}" != 1 ]; then
  _ahead="$(git -C "$REPO_ROOT" rev-list --count "origin/master..refs/heads/master" 2>/dev/null || echo 0)"
  if [ "${_ahead:-0}" -gt 0 ]; then
    die "local master is ${_ahead} commit(s) ahead of origin/master — consolidate + push before deploying (set DEPLOY_ALLOW_UNPUSHED=1 to override). Ahead: $(git -C "$REPO_ROOT" log --oneline origin/master..refs/heads/master | sed -n '1,5p' | tr '\n' '; ')"
  fi
fi

# --- idempotence stamp: skip when origin/master is unchanged since last success --
# The stamp records the origin/master sha of the last SUCCESSFUL apply of this
# exact request. If it still matches (and is younger than CONVERGE_STAMP_TTL), a
# repeated request is a no-op — this is what makes a burst of "converge" calls
# free. --force overrides; --print-plan always prints. TTL bounds the risk of a
# hand-edit drifting between converges being masked.
if [ "$PRINT_PLAN" != 1 ] && [ "$FORCE" != 1 ] && [ -f "$CONVERGE_STAMP_DIR/$SIG" ]; then
  read -r _s_sha _s_ts < "$CONVERGE_STAMP_DIR/$SIG" || true
  if [ -n "${_s_sha:-}" ] && [ "$_s_sha" = "$BASE" ] && [ -n "${_s_ts:-}" ] \
     && [ $(( $(date +%s) - _s_ts )) -lt "$CONVERGE_STAMP_TTL" ]; then
    info "no-op: ${DEPLOY_REF}@${BASE:0:9} already applied for this request $(( $(date +%s) - _s_ts ))s ago (< ${CONVERGE_STAMP_TTL}s TTL); pass --force to re-run"
    exit 0
  fi
fi

# --- ensure the dedicated clean worktree exists and is pinned to origin/master --
#
# The test must be "is this a USABLE git tree", not "does a .git entry exist".
# A worktree whose registration in $REPO_ROOT/.git/worktrees/<name> has been
# pruned or lost still carries a `.git` FILE pointing at that vanished gitdir,
# so testing `-d "$DEPLOY_WT/.git"` treats the dangling shell as healthy, skips
# creation, and then dies one line later at the WT_TOP check with the
# misleading "deploy worktree is not a git tree" (observed 2026-10-26: the
# ho-deploy registration was gone, the shell remained, and every converge died
# before Ansible started). `rev-parse --git-dir` is the honest question: it
# fails for the shell and succeeds only for a real tree.
if git -C "$DEPLOY_WT" rev-parse --git-dir >/dev/null 2>&1; then
  :
else
  # A path that exists but is not a usable git tree has to move out of the way:
  # `git worktree add` refuses to populate a non-empty directory. Quarantine it
  # rather than delete it — a deploy worktree is meant to be disposable, but
  # "meant to be" is not evidence, and a lost tree is unrecoverable.
  if [ -e "$DEPLOY_WT" ]; then
    QUARANTINE="${HERMES_QUARANTINE:-$HOME/.hermes/quarantine}"
    ORPHAN="$QUARANTINE/deploy-wt-orphan-$(date -u +%Y%m%dT%H%M%SZ)"
    mkdir -p "$QUARANTINE" || die "cannot create quarantine dir: $QUARANTINE"
    info "deploy worktree at $DEPLOY_WT is not a usable git tree; quarantining to $ORPHAN"
    mv "$DEPLOY_WT" "$ORPHAN" || die "failed to quarantine unusable deploy worktree: $DEPLOY_WT"
    # Drop any stale registration for the path we just moved aside, so
    # `worktree add` below cannot refuse with "already registered".
    git -C "$REPO_ROOT" worktree prune >/dev/null 2>&1 || true
  fi
  info "creating clean deploy worktree at $DEPLOY_WT"
  git -C "$REPO_ROOT" worktree add --quiet --detach "$DEPLOY_WT" origin/master \
    || die "failed to create deploy worktree"
fi

# Refuse to wipe if someone points DEPLOY_WT at the main checkout.
MAIN_TOP="$(git -C "$REPO_ROOT" rev-parse --show-toplevel 2>/dev/null || true)"
WT_TOP="$(git -C "$DEPLOY_WT" rev-parse --show-toplevel 2>/dev/null || true)"
[ -n "$WT_TOP" ] || die "deploy worktree is not a git tree: $DEPLOY_WT"
[ "$WT_TOP" != "$MAIN_TOP" ] || die "deploy worktree must differ from the working checkout"

# Restore the baseline even on a failed check/apply or signal. EXIT runs before
# fd 9 closes: restoration is part of the same exclusive deploy transaction.
if [ "$REF_REQUESTED" = 1 ]; then
  restore_master() {
    local status=$?
    trap - EXIT
    if ! git -C "$DEPLOY_WT" reset --hard --quiet "$MASTER_BASE" || ! git -C "$DEPLOY_WT" clean -fdq; then
      echo "deploy: ERROR: failed restoring origin/master in $DEPLOY_WT" >&2
      rm -f "$CONVERGE_STAMP_DIR/$SIG"
      status=1
    else
      info "restored origin/master@${MASTER_BASE:0:9}"
    fi
    exit "$status"
  }
  trap restore_master EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
fi

# Show (for audit) anything that will be discarded, then hard-reset.
DISCARD="$(git -C "$DEPLOY_WT" status --porcelain || true)"
[ -z "$DISCARD" ] || info "discarding local changes in $DEPLOY_WT:"$'\n'"$DISCARD"
git -C "$DEPLOY_WT" reset --hard --quiet "$BASE"
git -C "$DEPLOY_WT" clean -fdq

HEAD="$(git -C "$DEPLOY_WT" rev-parse HEAD)"
[ "$HEAD" = "$BASE" ] || die "deploy worktree not at $DEPLOY_REF ($HEAD != $BASE)"
[ -z "$(git -C "$DEPLOY_WT" status --porcelain)" ] \
  || die "deploy worktree is dirty after reset (unexpected)"

# Use the deploy worktree's ansible.cfg (origin/master), never the caller's
# possibly-stale/dirty checkout: config-as-code (task_timeout, forks, ssh args)
# must apply no matter which checkout invoked us.
if [ -f "$DEPLOY_WT/ansible.cfg" ]; then
  export ANSIBLE_CONFIG="$DEPLOY_WT/ansible.cfg"
elif [ -n "${ANSIBLE_CONFIG:-}" ]; then
  # Never let a caller's stale config silently apply; fall back to ansible's
  # normal lookup rather than an inherited value.
  unset ANSIBLE_CONFIG
fi

PLAYBOOK_ABS="$DEPLOY_WT/$PLAYBOOK"
[ -f "$PLAYBOOK_ABS" ] || die "playbook missing in clean worktree: $PLAYBOOK"

# --- runtime-checkout gate (Phase L): never deploy over a dirty runtime tree ---
# A dirty ~/.hermes/hermes-agent is a live-only change a later checkout would
# silently discard. Land it in the repo first (pr/ -> fork/main), then ff the
# checkout. Break-glass: --allow-dirty-runtime.
RUNTIME_GATE="$DEPLOY_WT/scripts/fleet/repo_drift_check.py"
if [ "$ALLOW_DIRTY_RUNTIME" != 1 ] && [ -f "$RUNTIME_GATE" ]; then
  if ! python3 "$RUNTIME_GATE" --runtime-gate \
        --manifest "$DEPLOY_WT/state/fleet/managed_files.json"; then
    die "dirty/off-ref runtime checkout — land the change in the repo then fast-forward it, or pass --allow-dirty-runtime"
  fi
fi

COMMON=(-i "$REPO_ROOT/inventory.ini" "$PLAYBOOK_ABS"
        -e "repo_dir=$DEPLOY_WT" "${LIMIT[@]}" "${EXTRA[@]}")

info "deploying $(basename "$PLAYBOOK") from ${DEPLOY_REF}@${BASE:0:9}"
info "  repo_dir=$DEPLOY_WT"

if [ "$PRINT_PLAN" = 1 ]; then
  printf '  %q ' "$PB_BIN" "${COMMON[@]}"; echo
  echo "  (then, unless --no-check, the same without --check)"
  exit 0
fi

# Hard wall-clock bound on each ansible run (2026-10-09). An intermittent
# remote-module stall on the memory/IO-tight manager otherwise hangs a converge
# forever (observed 400 s+, no output), which a retry loop then turned into a
# router flap. Bounded, the run fails fast: deploy.sh's --check aborts and the
# caller can retry. With the router cooldown guard (#419) retries no longer flap
# the router.
#
# The default 1800 s is generous headroom over a normal converge (a single node
# finishes well under a minute; the full fleet in a few minutes). A deployment
# with a known-long task can raise it (DEPLOY_TIMEOUT_S=3600); 0 disables it.
RUN_TIMEOUT="${DEPLOY_TIMEOUT_S:-1800}"
case "$RUN_TIMEOUT" in
  ''|*[!0-9]*) die "DEPLOY_TIMEOUT_S must be a non-negative integer of seconds (got '${DEPLOY_TIMEOUT_S:-}')" ;;
esac
# Normalize to base 10 so a leading-zero value (08/09) is not read as octal by
# the `-eq 0` test below (bash rejects `08` as an invalid octal integer).
RUN_TIMEOUT=$((10#$RUN_TIMEOUT))
run_pb() {
  if [ "$RUN_TIMEOUT" -eq 0 ]; then "$@"; else timeout -k 30 -s INT "$RUN_TIMEOUT" "$@"; fi
}
# timeout(1) exits 124 on timeout. 137 (128+SIGKILL) is NOT treated as a timeout:
# that KILL could equally come from an OOM or other kill of ansible-playbook.
is_timeout_rc() { [ "$1" = 124 ]; }

if [ "$DO_CHECK" = 1 ]; then
  CHECK=("${COMMON[@]}" --check)
  [ "$DIFF" = 1 ] && CHECK+=(--diff)
  info "check run: ${PB_BIN} ... --check"
  rc=0; run_pb "$PB_BIN" "${CHECK[@]}" || rc=$?
  if [ "$rc" != 0 ]; then
    if is_timeout_rc "$rc"; then die "ansible --check timed out after ${RUN_TIMEOUT}s; not applying"; fi
    die "ansible --check failed (rc=$rc); not applying"
  fi
fi

info "apply run"
# Capture to a file (NOT a pipe): a pipeline would report tee's status, not
# ansible's, and `timeout`'s 124 would be lost — the same vacuous-green mistake
# this guard exists to prevent. The log is echoed afterwards so the operator
# still sees the run.
rc=0; APPLY_LOG="$(mktemp)"; run_pb "$PB_BIN" "${COMMON[@]}" >"$APPLY_LOG" 2>&1 || rc=$?
cat "$APPLY_LOG"
if [ "$rc" != 0 ]; then
  rm -f "$APPLY_LOG"
  if is_timeout_rc "$rc"; then die "ansible apply timed out after ${RUN_TIMEOUT}s"; fi
  die "ansible apply failed (rc=$rc)"
fi

# VOID ≠ GREEN (2026-11-13). ansible-playbook exits 0 when `--limit` matches no
# host, so a converge against a group the node is not in reports success while
# having done nothing. That is how a stale lane_capacity.json survived five
# weeks of "successful" converges and kept the included ollama lane priced 164x
# above its sunk cost — the false green was the whole mechanism.
#
# Two checks, both read from the play's own output rather than trusting rc:
#   1. "skipping: no hosts matched" is fatal on its own. Nothing was deployed,
#      whatever rc says. This is the exact false green.
#   2. If a PLAY RECAP is present, at least one host must show ok>=1. A recap
#      whose every host is ok=0 is a void run. (Absent recap: some callers
#      substitute a test double, so we do not demand a recap — we only refuse
#      to call a recap-less, host-less run a success, which (1) already covers.)
if grep -q "skipping: no hosts matched" "$APPLY_LOG"; then
  rm -f "$APPLY_LOG"
  die "ansible matched NO hosts for this play — nothing was deployed (rc=0 is not success)"
fi
if grep -q "PLAY RECAP" "$APPLY_LOG" && ! grep -Eq '^[^ ].*:[[:space:]]*ok=[1-9]' "$APPLY_LOG"; then
  rm -f "$APPLY_LOG"
  die "ansible reported a play recap where no host reached ok>=1 — void run, not a deploy"
fi
rm -f "$APPLY_LOG"
info "done: $PLAYBOOK applied from ${DEPLOY_REF}@${BASE:0:9}"

# Record the idempotence stamp only on a fully successful apply.
mkdir -p "$CONVERGE_STAMP_DIR"
printf '%s %s\n' "$BASE" "$(date +%s)" > "$CONVERGE_STAMP_DIR/$SIG"

