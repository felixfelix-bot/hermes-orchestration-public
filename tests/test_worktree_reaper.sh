#!/usr/bin/env bash
# test_worktree_reaper.sh — hermetic tests for the worktree build-artifact reaper
#
# Builds a fake $HOME (tests/make_reaper_fixture.py), runs the policy engine and
# the wrapper against it, and asserts every guard fires.  Touches nothing real:
# HOME and the kanban root are redirected into the fixture.
#
# New in 2026-09-19: the consolidation HARD GATE (Felix 2026-09-13) — dirty
# worktree / unpushed commit / non-git unit must all refuse; a consolidated unit
# must reap.  Also: blocked-tier default is now 30d, home project roots are
# scanned, board-text refs protect non-terminal cards only, and a live compiler
# process protects its unit.
#
# Usage: bash tests/test_worktree_reaper.sh
# Exit: 0 all pass, 1 failures.
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REAPER="$REPO_ROOT/scripts/ops/disk-cleanup/worktree-build-artifact-reaper.sh"
PLANNER="$REPO_ROOT/scripts/ops/disk-cleanup/reaper_plan.py"
FIX="${REAPER_TEST_ROOT:-$HOME}/reaper-fixture-test"
MIN=2                      # MB; fixture trees are 3M (eligible) or ~1M (small)
PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); printf '  PASS  %s\n' "$1"; }
bad()  { FAIL=$((FAIL+1)); printf '  FAIL  %s\n' "$1"; }
check(){ if [ "$2" = "$3" ]; then ok "$1"; else bad "$1 (expected '$3', got '$2')"; fi; }

rm -rf "$FIX"; mkdir -p "$FIX"
python3 "$REPO_ROOT/tests/make_reaper_fixture.py" "$FIX" >/dev/null || { echo "fixture build FAILED"; exit 1; }

# mk_git <dir>: make <dir> a consolidated git checkout (clean + HEAD pushed)
mk_git() {
  git init -q -b main "$1"
  git -C "$1" -c user.email=t@t -c user.name=t commit -q --allow-empty -m init
  local bare="$FIX/remotes/$(echo "${1#$FIX/}" | tr '/' '_').git"
  git init --bare -q "$bare"
  git -C "$1" remote add origin "$bare"
  git -C "$1" push -q origin main:refs/heads/main
}

export HOME="$FIX"
export REAPER_KANBAN_HOME="$FIX/.hermes/kanban"
WT="$FIX/worktrees"
PLAN1="$FIX/plan1.tsv"; PLAN2="$FIX/plan2.tsv"; PLAN3="$FIX/plan3.tsv"
LOG3="$FIX/reaper.log"; SUM3="$FIX/summary.json"

# a live holder inside one workspace's build tree (open-fd guard)
tail -f "$WT/t_holder/node_modules/held.txt" >/dev/null 2>&1 &
HOLDER=$!
# a live builder whose cwd is a candidate unit (live-build-proc guard).
# 2026-09-25: node-b runs an exec-argv0 security shim (coreutils are single-name
# dispatch wrappers), which refuses `exec -a cargo /bin/sleep` ("Requested
# utility `cargo` does not match executable name") and equally refuses copies
# or symlinks of a coreutils binary renamed to cargo.  Run a real script
# *named* cargo instead: /proc/<pid>/cmdline then honestly contains
# ".../bin/cargo", which reaper_plan.py detects via its BUILD_CMD token set —
# the same signal a real `cargo build` produces.  exe basename is the script's
# interpreter, hence the ":bash" suffix in the assertion below.
mkdir -p "$FIX/bin"
printf '#!/bin/bash\n# reaper test fixture: a legitimately-named builder process\nsleep 180\n' >"$FIX/bin/cargo"
chmod +x "$FIX/bin/cargo"
( cd "$WT/t_building" && exec "$FIX/bin/cargo" ) &
BUILDER=$!
sleep 1

echo "== 1. plan only, default policy (--min-size-mb $MIN) =="
python3 "$PLANNER" --min-size-mb "$MIN" --summary "$FIX/summary1.json" >"$PLAN1" 2>"$FIX/plan1.err"
prc=$?
check "planner exit 0" "$prc" "0"
check "planner stderr empty" "$([ -s "$FIX/plan1.err" ] && cat "$FIX/plan1.err" || echo none)" "none"
del=$(awk -F'\t' '$1=="DELETE"{print $4}' "$PLAN1" | xargs -r -n1 basename | sort | tr '\n' ' ')
check "DELETE basenames" "$del" "node_modules node_modules node_modules target target "
check "exactly 5 deletes" "$(grep -c '^DELETE' "$PLAN1")" "5"
check "no unreadable boards" "$(grep -c '"unreadable_boards": \[\]' "$FIX/summary1.json")" "1"
check "blocked default is 30d in summary" "$(grep -c '"blocked_stale_days": 30' "$FIX/summary1.json")" "1"
check "projects scanned by default" "$(grep -c '"include_projects": true' "$FIX/summary1.json")" "1"

rsn() { awk -F'\t' -v p="$1" '$4 ~ p {print $5}' "$PLAN1"; }
cls() { awk -F'\t' -v p="$1" '$4 ~ p {print $6}' "$PLAN1"; }
check "project class is not scratch"      "$(cls 'repos/proj/node_modules')"        "project"
check "active card protects nested tree"  "$(rsn 't_active/lib/node_modules')"      "skip:protected($WT/t_active)"
check "todo card protects"                "$(rsn 't_todo/node_modules')"            "skip:active:todo"
check "shared dir kind protects"          "$(rsn 't_shared/inst/node_modules')"     "skip:protected-kind(dir)"
check "blocked needs policy"              "$(rsn 't_blocked/node_modules')"         "blocked-needs-policy"
check "48h hard floor"                    "$(rsn 't_fresh/node_modules')"           "fresh(<48h)"
check "7d policy floor"                   "$(rsn 't_fresh_policy/build')"           "fresh(<7d)"
check "small tree skipped"                "$(rsn 't_small/node_modules')"           "small(<${MIN}M)"
check "symlinked tree never followed"     "$(rsn 't_symlink/node_modules')"         "symlink"
check "git-tracked content vetoes"        "$(rsn 't_tracked/node_modules')"         "git-tracked-content"
check "open fd vetoes"                    "$(rsn 't_holder/node_modules')"          "open-fd"
check "protect file honoured"             "$(rsn 'protected-ws/node_modules')"      "skip:protected($WT/protected-ws)"

echo "== 1b. consolidation HARD GATE (Felix 2026-09-13) =="
check "consolidated unit is eligible"     "$(awk -F'\t' '$4 ~ /t_done/ {print $1}' "$PLAN1")" "DELETE"
check "dirty worktree refused"            "$(rsn 't_dirty/node_modules')"    "needs-decision:dirty-worktree(1 path(s))"
check "unpushed commit refused"           "$(rsn 't_unpushed/node_modules')" "needs-decision:unpushed-commits(1)"
check "non-git unit refused"              "$(rsn 't_nogit/node_modules')"    "needs-decision:not-a-git-repo"
check "guard counts recorded (guard_counts + skip_reasons)" "$(grep -c '"needs-decision:dirty-worktree": 1' "$FIX/summary1.json")" "2"
check "guard examples recorded"           "$(grep -c 't_dirty/node_modules' "$FIX/summary1.json")" "1"

echo "== 1c. board-text ownership + live-build-process guards =="
check "non-terminal board-text ref protects" "$(rsn 'coldrev-sentinel/node_modules')" "needs-decision:board-text-ref(test:t999(review))"
check "live compiler protects its unit"      "$(rsn 't_building/target')"             "live-build-proc:${BUILDER}:bash"
check "live-build-proc counted"              "$(grep -c '"live-build-proc"\|live-build-proc' "$PLAN1")" "1"
nd_plan=$(awk -F'\t' '$6=="orphan" && $5 ~ /^needs-decision/ {print $4}' "$PLAN1")
check "orphan refused by board text"     "$(echo "$nd_plan" | grep -c 'coldrev-sentinel')" "1"

echo "== 2. --include-blocked (the policy switch) + 30d default =="
python3 "$PLANNER" --min-size-mb "$MIN" --include-blocked --blocked-stale-days 14 >"$PLAN2" 2>/dev/null
check "blocked + stale(14d) becomes eligible" "$(awk -F'\t' '$4 ~ /t_blocked/ {print $1}' "$PLAN2")" "DELETE"
python3 "$PLANNER" --min-size-mb "$MIN" --include-blocked >"$PLAN3" 2>/dev/null
check "blocked + 20d stays skipped at the 30d default" "$(awk -F'\t' '$4 ~ /t_blocked/ {print $1}' "$PLAN3")" "SKIP"
check "  reason names the 30d gate" "$(awk -F'\t' '$4 ~ /t_blocked/ {print $5}' "$PLAN3")" "blocked-fresh(<30d)"

echo "== 3. wrapper: dry-run must not delete =="
bash "$REAPER" --dry-run --min-size-mb "$MIN" --only-if-free-gb 0 --log "$FIX/dry.log" --plan "$FIX/dry.plan" >"$FIX/dry.stdout" 2>&1
check "dry-run exit 0" "$?" "0"
check "dry-run deleted nothing" "$([ -d "$WT/t_done/target" ] && echo present)" "present"
check "dry-run stdout silent" "$(wc -c <"$FIX/dry.stdout")" "0"
check "dry-run logged the guard counts" "$(grep -c 'guards: .* needs-decision' "$FIX/dry.log")" "1"
check "dry-run logged NEEDS-DECISION lines" "$(grep -c '^NEEDS-DECISION' "$FIX/dry.log")" "$(awk -F'\t' '$5 ~ /^needs-decision/ {n++} END{print n+0}' "$FIX/dry.plan")"

echo "== 4. wrapper: --execute with the blocked tier enabled =="
bash "$REAPER" --execute --min-size-mb "$MIN" --include-blocked --blocked-stale-days 14 \
      --only-if-free-gb 0 --log "$LOG3" --plan "$FIX/exec.plan" --summary "$SUM3" >"$FIX/exec.stdout" 2>&1
check "execute exit 0" "$?" "0"
check "stdout silent on success" "$(wc -c <"$FIX/exec.stdout")" "0"
kept=0
# worktree units live under $WT, the project unit under $FIX/repos
for p in "$WT/t_done/target" "$WT/t_old_ok/node_modules" "$WT/t_cancelled/target" \
         "$WT/orphan_ws/node_modules" "$WT/t_blocked/node_modules" "$FIX/repos/proj/node_modules"; do
  [ -e "$p" ] && { bad "expected deleted: $p"; kept=$((kept+1)); }
done
[ "$kept" = 0 ] && ok "all 6 eligible trees deleted (incl. blocked tier + project root)"
surv=0
for p in "t_active/lib/node_modules" "t_todo/node_modules" "t_shared/inst/node_modules" \
         "t_fresh/node_modules" "t_fresh_policy/build" "t_small/node_modules" \
         "t_symlink/node_modules" "t_tracked/node_modules" "t_holder/node_modules" \
         "protected-ws/node_modules" "coldrev-sentinel/node_modules" "t_dirty/node_modules" \
         "t_unpushed/node_modules" "t_nogit/node_modules" "t_building/target"; do
  [ -e "$WT/$p" ] && surv=$((surv+1)) || bad "should have survived: $p"
done
[ -e "$FIX/realstore" ] && surv=$((surv+1)) || bad "should have survived: $FIX/realstore"
[ "$surv" = 16 ] && ok "all 16 protected/refused trees survived"
check "6 DELETED log lines" "$(grep -c 'DELETED' "$LOG3")" "6"
check "0 FAILED log lines" "$(grep -c 'FAILED' "$LOG3")" "0"
check "summary delete_count=6" "$(grep -c '"delete_count": 6' "$SUM3")" "1"
if grep -q 'BEFORE df -h' "$LOG3" && grep -q 'AFTER df -h' "$LOG3"; then ok "df before/after logged"; else bad "df before/after missing"; fi
if grep -q 'exit=$0' "$LOG3" || grep -q 'execute=1' "$LOG3"; then ok "run header logged"; else bad "run header missing"; fi

echo "== 5. idempotent second run =="
bash "$REAPER" --execute --min-size-mb "$MIN" --include-blocked --only-if-free-gb 0 \
      --log "$FIX/reaper2.log" --plan "$FIX/plan5.tsv" >/dev/null 2>&1
check "second run exit 0" "$?" "0"
check "second run deletes nothing" "$(grep -c 'DELETED' "$FIX/reaper2.log")" "0"

echo "== 6. headroom gate =="
# --only-if-free-gb N means: do nothing when free >= N GB.  A small N (well
# below any real machine's free space) exercises the no-action branch; the
# original test used 99999, which can never be >= free space and so always
# reaped instead of gating.
bash "$REAPER" --execute --min-size-mb "$MIN" --only-if-free-gb 1 --log "$FIX/gate.log" --plan "$FIX/gate.plan" >/dev/null 2>&1
check "headroom gate exits 0" "$?" "0"
if grep -q 'headroom sufficient' "$FIX/gate.log"; then ok "headroom gate logged"; else bad "headroom gate not logged"; fi

echo "== 7. holder-count self-test (regression: empty lsof output != 1 holder) =="
bash "$REAPER" --self-test >"$FIX/selftest.out" 2>&1
check "self-test exit 0" "$?" "0"
check "self-test all ok" "$(grep -c 'self-test: 3 ok, 0 failed' "$FIX/selftest.out")" "1"

echo "== 8. an open fd inside a candidate tree prevents deletion end-to-end =="
JIT="$WT/jit_holder/node_modules"
mkdir -p "$JIT"
mk_git "$WT/jit_holder"
head -c 3145728 /dev/zero >"$JIT/blob.bin"
: >"$JIT/held2.txt"
TS_JIT=$(date -d '30 days ago' +%s)
touch -d "@$TS_JIT" "$JIT/blob.bin" "$JIT/held2.txt" "$JIT"
tail -f "$JIT/held2.txt" >/dev/null 2>&1 &
HOLDER2=$!
sleep 1
bash "$REAPER" --execute --min-size-mb "$MIN" --only-if-free-gb 0 \
      --log "$FIX/jit.log" --plan "$FIX/jit.plan" >/dev/null 2>&1
check "jit run exit 0" "$?" "0"
check "jit run deleted nothing" "$(grep -c 'DELETED' "$FIX/jit.log")" "0"
check "open-fd holder vetoed the tree" "$(grep -c 'open-fd' "$FIX/jit.log" "$FIX/jit.plan" | awk -F: '{s+=$2} END{print (s>0)?1:0}')" "1"
check "held tree still present" "$([ -e "$JIT" ] && echo present)" "present"
kill "$HOLDER2" 2>/dev/null

kill "$HOLDER" 2>/dev/null
kill "$BUILDER" 2>/dev/null
rm -rf "$FIX"
echo
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" = 0 ] || exit 1
exit 0
