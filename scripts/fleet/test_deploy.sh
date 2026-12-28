#!/usr/bin/env bash
# Tests for scripts/deploy.sh (Phase L / L0).
#
# Verifies the repo-first contract:
#   1. deploy source is a dedicated worktree at origin/master, never the caller's
#      checkout (so a dirty/active workspace is never clobbered)
#   2. `--check` runs before apply
#   3. a dirty deploy worktree is reset (audit-printed), not applied dirty
#   4. non-orchestration dirs are refused
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
DEPLOY="$HERE/../deploy.sh"
[ -f "$DEPLOY" ] || { echo "FAIL: deploy.sh not found at $DEPLOY"; exit 1; }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
ok()   { echo "  ok: $1"; pass=$((pass+1)); }
bad()  { echo "  FAIL: $1"; fail=$((fail+1)); }

# --- fixture: bare origin + clone (simulated orchestration repo) --------------
ORIGIN="$TMP/origin.git"
REPO="$TMP/repo"
git init -q --bare "$ORIGIN"
git init -q "$REPO"
git -C "$REPO" remote add origin "$ORIGIN"
cat > "$REPO/inventory.ini" <<'INI'
[managers]
localhost ansible_connection=local
INI
cat > "$REPO/playbook-test.yml" <<'YML'
---
- hosts: managers
  gather_facts: false
  tasks: [{ debug: { msg: "noop" } }]
YML
git -C "$REPO" add -A
git -C "$REPO" -c user.email=t@t -c user.name=t commit -qm "init"
git -C "$REPO" push -q origin HEAD:master

# stub ansible-playbook: record each invocation, exit 0
STUB="$TMP/ansible-playbook"
cat > "$STUB" <<'SH'
#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG"
exit 0
SH
chmod +x "$STUB"
export STUB_LOG="$TMP/calls.log"

run_deploy() {
  : > "$STUB_LOG"
  HERMES_ORCH_REPO="$REPO" \
  HERMES_DEPLOY_WT="$TMP/deploy" \
  ANSIBLE_PLAYBOOK_BIN="$STUB" \
  CONVERGE_QUEUE_DIR="$TMP/cq" \
  CONVERGE_STAMP_DIR="$TMP/cstamp" \
  CONVERGE_STAMP_TTL=0 \
    bash "$DEPLOY" playbook-test.yml --no-fetch "$@"
}

echo "== 1. prints a plan using the deploy worktree at origin/master =="
if out="$(run_deploy --print-plan)" && echo "$out" | grep -q "repo_dir=$TMP/deploy"; then
  ok "repo_dir points at the dedicated worktree"
else
  bad "expected repo_dir=$TMP/deploy in plan; got: $out"
fi
echo "$out" | grep -q "$TMP/deploy/playbook-test.yml" \
  && ok "playbook resolved inside the deploy worktree" \
  || bad "playbook not resolved inside deploy worktree"

echo "== 2. check runs before apply =="
run_deploy >/dev/null 2>&1 || true
n=$(wc -l < "$STUB_LOG")
if [ "$n" -eq 2 ]; then ok "two ansible invocations (check + apply)"; else bad "expected 2 calls, got $n"; fi
if head -1 "$STUB_LOG" | grep -q -- "--check"; then ok "first call is --check"; else bad "first call missing --check"; fi
if tail -1 "$STUB_LOG" | grep -q -- "--check"; then bad "apply call must not contain --check"; else ok "apply call has no --check"; fi

echo "== 3. active (dirty) caller checkout is never clobbered =="
echo "work in progress" > "$REPO/dirty-workspace.txt"
run_deploy >/dev/null 2>&1 || true
[ -f "$REPO/dirty-workspace.txt" ] \
  && ok "uncommitted caller file preserved" \
  || bad "caller workspace was clobbered"

echo "== 4. dirty deploy worktree is reset, not applied dirty =="
mkdir -p "$TMP/deploy"
echo "stale" > "$TMP/deploy/stale-scratch.txt"
run_deploy >/dev/null 2>&1 || true
[ -f "$TMP/deploy/stale-scratch.txt" ] \
  && bad "stale file in deploy worktree not reset" \
  || ok "deploy worktree reset to origin/master"

echo "== 5. refuses a non-orchestration directory =="
if HERMES_ORCH_REPO="$TMP" HERMES_DEPLOY_WT="$TMP/deploy2" \
     ANSIBLE_PLAYBOOK_BIN="$STUB" bash "$DEPLOY" playbook-test.yml --no-fetch 2>/dev/null; then
  bad "expected refusal for a non-orchestration dir"
else
  ok "refused a non-orchestration dir"
fi

echo
echo "deploy.sh tests: $pass passed, $fail failed"
[ "$fail" -eq 0 ]
