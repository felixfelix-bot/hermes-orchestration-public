#!/usr/bin/env bash
# test_deploy_lock_wait.sh — deploy.sh lock behaviour under contention.
#
# OWNER / --direct path (pr/converge-stampede-guard split the paths out): WAIT
# for the lock, then fail naming the wait — the 2026-10-09 contract.
#   2026-10-09: deploy.sh used `flock -n` (fail instantly). Callers worked around
#   it with hand-rolled retry loops (`for i in $(seq 1 60); do deploy.sh ...`),
#   which get orphaned across gateway restarts and then notify the operator as
#   "exited (exit code None)" with empty output — an unactionable page. The fleet
#   convention everywhere else is `flock -w` with a *_LOCK_WAIT env var
#   (hermes-build-run, hermes-proteomics-run, bulk-serial.sh, kanban-gc).
#
# DEFAULT (non-owner) path: a caller that finds the lock held ENQUEUES its
# request and waits for the drain — it never runs a second converge. That path is
# exercised in scripts/fleet/test_deploy_queue.sh.
#
# Hermetic: own HERMES_DEPLOY_WT (isolated lock) + stamp/queue dirs + a stub
# ansible-playbook, so no real host is ever touched.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$HERE/../.." && pwd)"
PLAYBOOK="playbook-monitor-integrity.yml"

fails=0
check() { # check <desc> <needle> <file>
  if grep -q -- "$2" "$3"; then echo "  ok   - $1"; else
    echo "  FAIL - $1 (wanted: $2)"; sed -n '1,6p' "$3" | sed 's/^/        /'; fails=$((fails+1))
  fi
}

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export HERMES_ORCH_REPO="$REPO_ROOT"
export HERMES_DEPLOY_WT="$TMP/wt"          # isolated lock: $TMP/wt.lock
export CONVERGE_STAMP_DIR="$TMP/stamp"     # never touch the real stamp dir
export CONVERGE_QUEUE_DIR="$TMP/cq"        # never touch the real queue
export CONVERGE_STAMP_TTL=0
LOCK="${HERMES_DEPLOY_WT}.lock"
mkdir -p "$TMP"

# stub ansible so [D] applies nothing to a real host.
STUB="$TMP/ansible-playbook"
printf '#!/usr/bin/env bash\nexit 0\n' > "$STUB"; chmod +x "$STUB"
export ANSIBLE_PLAYBOOK_BIN="$STUB"

echo "deploy lock-wait test (lock: $LOCK)"

# --- hold the lock in a child for 8s, then exercise deploy.sh under contention
flock -x "$LOCK" -c 'sleep 8' &
HOLDER=$!
sleep 0.5

echo "[A] --direct, DEPLOY_LOCK_WAIT=2 under contention -> wait, then fail naming the wait"
DEPLOY_LOCK_WAIT=2 bash "$REPO_ROOT/scripts/deploy.sh" --direct --no-check "$PLAYBOOK" >"$TMP/a.out" 2>&1
check "waited 2s before giving up" "after waiting 2s" "$TMP/a.out"

echo "[B] --direct, DEPLOY_LOCK_WAIT=0 -> old fail-fast behaviour preserved"
DEPLOY_LOCK_WAIT=0 bash "$REPO_ROOT/scripts/deploy.sh" --direct --no-check "$PLAYBOOK" >"$TMP/b.out" 2>&1
check "failed fast" "another deploy is in progress (lock:" "$TMP/b.out"

echo "[C] invalid DEPLOY_LOCK_WAIT -> rejected"
DEPLOY_LOCK_WAIT=abc bash "$REPO_ROOT/scripts/deploy.sh" --direct --no-check "$PLAYBOOK" >"$TMP/c.out" 2>&1
check "non-numeric rejected" "must be a non-negative integer" "$TMP/c.out"

wait "$HOLDER" 2>/dev/null

echo "[D] lock free -> proceeds past the lock (no lock error)"
DEPLOY_LOCK_WAIT=5 bash "$REPO_ROOT/scripts/deploy.sh" --no-check "$PLAYBOOK" >"$TMP/d.out" 2>&1
if grep -q "another deploy is in progress" "$TMP/d.out"; then
  echo "  FAIL - [D] still reported lock contention after the holder exited"
  fails=$((fails+1))
else
  echo "  ok   - [D] acquired the free lock"
fi

if [ "$fails" -eq 0 ]; then echo "PASS"; exit 0; fi
echo "FAILED ($fails)"; exit 1
