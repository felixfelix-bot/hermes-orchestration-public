#!/usr/bin/env bash
# test_deploy_queue.sh — deploy.sh queue-aware contention behaviour
# (pr/converge-stampede-guard).
#
# When a NON-owner caller finds the deploy lock held it must ENQUEUE its request
# and wait for the single-owner drain — never run a second full converge.
#   [A] contention, no drain -> enqueues a request, then fails naming the wait
#   [B] contention + a drain result -> waiter returns the drain's rc + tail
#   [C] --enqueue -> enqueues and returns immediately (fire-and-forget)
#   [D] idempotence stamp -> an unchanged origin/master sha is a no-op (no
#       ansible run); a stale TTL re-runs
#
# Hermetic: own HERMES_DEPLOY_WT + queue/stamp dirs + a stub ansible-playbook.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY="$HERE/../deploy.sh"
[ -f "$DEPLOY" ] || { echo "FAIL: deploy.sh not found at $DEPLOY"; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
pass=0; fail=0
ok()  { echo "  ok: $1"; pass=$((pass+1)); }
bad() { echo "  FAIL: $1"; fail=$((fail+1)); }

# --- fixture: bare origin + clone (simulated orchestration repo) --------------
ORIGIN="$TMP/origin.git"; REPO="$TMP/repo"
git init -q --bare "$ORIGIN"
git init -q "$REPO"
git -C "$REPO" remote add origin "$ORIGIN"
printf '[managers]\nlocalhost ansible_connection=local\n' > "$REPO/inventory.ini"
printf -- '---\n- hosts: managers\n  gather_facts: false\n  tasks: [{ debug: { msg: "noop" } }]\n' > "$REPO/playbook-test.yml"
git -C "$REPO" add -A
git -C "$REPO" -c user.email=t@t -c user.name=t commit -qm init
git -C "$REPO" push -q origin HEAD:master

STUB="$TMP/ansible-playbook"
printf '#!/usr/bin/env bash\necho "$*" >> "%s"\nexit 0\n' "$TMP/calls.log" > "$STUB"
chmod +x "$STUB"

LOCK="$TMP/wt.lock"
export HERMES_ORCH_REPO="$REPO"
export HERMES_DEPLOY_WT="$TMP/wt"
export ANSIBLE_PLAYBOOK_BIN="$STUB"

echo "deploy queue test (lock: $LOCK)"

# --- [A] contention with no drain -> enqueue, then bounded failure ------------
flock -x "$LOCK" -c 'sleep 20' &
HOLDER=$!
sleep 0.5

echo "[A] contention, no drain -> enqueue + fail naming the wait"
QA="$TMP/qa"
outA="$(CONVERGE_QUEUE_DIR="$QA" DEPLOY_QUEUE_WAIT=3 \
        bash "$DEPLOY" playbook-test.yml --no-fetch --no-check 2>&1 || true)"
if printf '%s' "$outA" | grep -q "did not complete within 3s"; then ok "bounded wait honoured"; else bad "no bounded-wait message: $outA"; fi
if ls "$QA"/*.req >/dev/null 2>&1; then ok "request was enqueued"; else bad "no .req enqueued"; fi

# --- [B] contention + fake drain result -> waiter returns drain rc + tail ------
echo "[B] contention + drain result -> waiter returns rc=0 + tail"
QB="$TMP/qb"; mkdir -p "$QB/results"
sigB="$(printf '%s\037' playbook-test.yml --no-fetch --no-check | sha256sum | awk '{print $1}')"
CONVERGE_QUEUE_DIR="$QB" DEPLOY_QUEUE_WAIT=15 \
  bash "$DEPLOY" playbook-test.yml --no-fetch --no-check >"$TMP/b.out" 2>&1 &
DPID=$!
sleep 2
printf 'ts=%s\nrc=0\n' "$(date +%s%N)" > "$QB/results/$sigB.done"
printf 'FAKE-DRAIN-TAIL\n' > "$QB/results/$sigB.tail"
wait "$DPID"; rcB=$?
[ "$rcB" -eq 0 ] && ok "waiter exited 0 on drain success" || bad "waiter rc=$rcB"
grep -q "FAKE-DRAIN-TAIL" "$TMP/b.out" && ok "waiter surfaced the drain tail" || bad "tail not surfaced"
wait "$HOLDER" 2>/dev/null

# --- [C] --enqueue -> fire and forget ----------------------------------------
echo "[C] --enqueue -> returns immediately, request spooled"
QC="$TMP/qc"
CONVERGE_QUEUE_DIR="$QC" bash "$DEPLOY" playbook-test.yml --no-fetch --enqueue >"$TMP/c.out" 2>&1
rcC=$?
[ "$rcC" -eq 0 ] && ok "--enqueue exited 0" || bad "--enqueue rc=$rcC"
ls "$QC"/*.req >/dev/null 2>&1 && ok "request spooled" || bad "no request spooled"

# --- [D] idempotence stamp ----------------------------------------------------
echo "[D] stamp: unchanged sha is a no-op; stale TTL re-runs"
run_stamped() { CONVERGE_STAMP_DIR="$TMP/stamp" CONVERGE_STAMP_TTL="$1" \
  bash "$DEPLOY" playbook-test.yml --no-fetch --no-check >/dev/null 2>&1; }
: > "$TMP/calls.log"
run_stamped 3600
n1=$(wc -l < "$TMP/calls.log")
[ "$n1" -ge 1 ] && ok "first run applied (ansible called $n1)" || bad "first run did not apply"
: > "$TMP/calls.log"
run_stamped 3600
n2=$(wc -l < "$TMP/calls.log")
[ "$n2" -eq 0 ] && ok "second run was a stamp no-op (0 ansible calls)" || bad "stamp did not short-circuit ($n2 calls)"
: > "$TMP/calls.log"
run_stamped 0
n3=$(wc -l < "$TMP/calls.log")
[ "$n3" -ge 1 ] && ok "stale TTL re-ran ($n3 calls)" || bad "stale TTL did not re-run"

echo
echo "deploy queue tests: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
