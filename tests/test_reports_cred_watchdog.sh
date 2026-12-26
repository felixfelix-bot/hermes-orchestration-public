#!/usr/bin/env bash
# test_reports_cred_watchdog.sh — hermetic proof harness for
# scripts/security/reports_cred_watchdog.py (cards t_4765274f / t_69cab3aa).
#
# Shell twin of tests/test_reports_cred_watchdog.py: the pytest suite is the
# primary gate (run `python3 -m pytest tests/test_reports_cred_watchdog.py`),
# this harness additionally proves the DEPLOYED shape - the script invoked as a
# real `python3 <path>` subprocess, with its exit status read by the shell and
# its stderr captured separately.
#
# Uses a SYNTHETIC rule set with dummy literals (never a real credential) and a
# throw-away root, then asserts the four behaviours the card requires:
#   1. an un-allow-listed hit is REPORTED (rule id + path, no literal) - on
#      stdout AND stderr
#   2. a clean surface is SILENT (empty stdout == healthy)
#   3. an allow-listed published fixture is NOT an alert, but a CHANGE in its
#      count is still printed (no silent regrowth)
#   4. an unusable rule set FAILS CLOSED (reported, never "clean")
# Plus policy-table hygiene (catch-all glob refused, stale id-glob warned) and
# REAL exit-code assertions - never `cmd; echo "rc=$?"` after a pipe, where $?
# is the last stage's status and a red run reads as green.
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
WATCH="$HERE/../scripts/security/reports_cred_watchdog.py"
T="$(mktemp -d "${TMPDIR:-/tmp}/rwtest.XXXXXX")"
FAIL=0
OUT=""
ERR=""
RC=""          # set only by run(); check_rc fails loudly if it is still unset

T_RULE="test-fixture-abc"
T_FIX="hexpriv_doc_test_fixture"
T_RULE_LIT="DUMMY-NOT-A-REAL-SECRET-0001"
T_FIX_LIT="DUMMY-PUBLISHED-FIXTURE-0002"

[ -f "$WATCH" ] || { echo "FAIL watchdog not found at $WATCH"; exit 1; }

cat > "$T/rules.json" <<EOF
{"rules": [
  {"id": "$T_RULE", "literal": "$T_RULE_LIT", "replacement": "RETRIEVE_FROM_VAULT"},
  {"id": "$T_FIX", "literal": "$T_FIX_LIT", "replacement": "PUBLISHED_FIXTURE", "db_scan": false}
]}
EOF
mkdir -p "$T/root/sub"
printf 'line one\nvalue=%s\n' "$T_RULE_LIT" > "$T/root/a.txt"
printf 'echo %s\n' "$T_FIX_LIT" > "$T/root/sub/ci.log"
printf '%s\t%s\t%s\t%s\n' "$T_FIX" "sub/*.log" "t_4765274f" "test: published fixture in CI log" > "$T/allow.txt"

# point every path the watchdog reads at this throw-away tree.
# OUT = stdout, ERR = stderr, RC = the watchdog's real exit status.
run() {  # run [rules] [allow] [baseline]
  local rules="${1:-$T/rules.json}" allow="${2:-$T/allow.txt}" base="${3:-$T/base.json}"
  OUT="$(REPORTS_CRED_ROOT="$T/root" REPORTS_CRED_RULES="$rules" \
         REPORTS_CRED_ALLOWLIST="$allow" REPORTS_CRED_BASELINE="$base" \
         2>"$T/.stderr" python3 "$WATCH")"
  RC=$?
  ERR="$(cat "$T/.stderr" 2>/dev/null || true)"
}
check() {  # check <label> <expect: yes|no> <substring>   [searches stdout]
  local label="$1" want="$2" needle="${3:-}"
  if [ "$want" = yes ]; then
    if printf '%s' "$OUT" | grep -qF -- "$needle"; then echo "PASS $label"; else
      echo "FAIL $label (missing on stdout: $needle)"; echo "--- stdout ---"; printf '%s\n' "$OUT"; FAIL=1; fi
  else
    if printf '%s' "$OUT" | grep -qF -- "$needle"; then
      echo "FAIL $label (unexpected on stdout: $needle)"; echo "--- stdout ---"; printf '%s\n' "$OUT"; FAIL=1
    else echo "PASS $label"; fi
  fi
}
check_rc() {  # check_rc <label> <expected rc>
  local label="$1" want="$2"
  if [ -z "$RC" ]; then
    echo "FAIL $label (no run() yet - nothing to assert against)"; FAIL=1; return
  fi
  if [ "$RC" -eq "$want" ]; then echo "PASS $label (exit=$RC)"; else
    echo "FAIL $label (exit=$RC, want $want)"; printf '%s\n' "$OUT"; FAIL=1; fi
}
check_silent() {  # check_silent <label>
  if [ -z "$OUT" ]; then echo "PASS $1 (empty stdout)"; else
    echo "FAIL $1 (stdout not empty)"; printf '%s\n' "$OUT"; FAIL=1; fi
}
check_err_empty() {  # check_err_empty <label>
  if [ -z "$ERR" ]; then echo "PASS $1"; else
    echo "FAIL $1 (stderr not empty)"; printf '%s\n' "$ERR"; FAIL=1; fi
}
check_no_literal() {  # check_no_literal <label>: neither stream may carry one
  local label="$1" bad=0
  for s in "$OUT" "$ERR"; do
    printf '%s' "$s" | grep -qF -- "$T_RULE_LIT" && bad=1
    printf '%s' "$s" | grep -qF -- "$T_FIX_LIT" && bad=1
    printf '%s' "$s" | grep -qF -- "RETRIEVE_FROM_VAULT" && bad=1
    printf '%s' "$s" | grep -qF -- "literal_bytes" && bad=1
  done
  if [ "$bad" -eq 0 ]; then echo "PASS $label"; else
    echo "FAIL $label (literal or marker leaked)"; FAIL=1; fi
}

echo "== 1. un-allow-listed hit is reported, allow-listed fixture is not an alert =="
run; check_rc "reported run exits 0" 0; echo "$OUT"
check "reports un-allow-listed rule" yes "RULE $T_RULE  a.txt  n=1"
check "fixture not in UN-ALLOW-LISTED" no "RULE $T_FIX  sub/ci.log  n=1"
check "fixture counted as ALLOW-LISTED" yes "RULE $T_FIX: now=1 baseline=0"
check_no_literal "no literal bytes in either stream"
check_err_empty "stderr empty on a normal finding"

echo "== 2. clean surface is silent =="
rm -f "$T/root/a.txt"
run; check_rc "clean run exits 0" 0
check_silent "silent when clean"

echo "== 3. allow-listed count change is reported (no silent regrowth) =="
printf 'echo %s\n' "$T_FIX_LIT" > "$T/root/sub/ci2.log"
run; echo "$OUT"
check "count change reported" yes "RULE $T_FIX: now=2 baseline=1"
check "still no alert for allow-listed" no "UN-ALLOW-LISTED"
run
check_silent "silent after baseline update"

echo "== 4. unusable rule set fails closed =="
run "$T/missing.json"; echo "$OUT"
check "fail-closed on missing rule set" yes "RULE SET USABLE? NO"
check_rc "fail-closed exits 0 (a crash would hide the finding)" 0
check_err_empty "fail-closed run leaves stderr empty"
: > "$T/empty.json"
run "$T/empty.json"; echo "$OUT"
check "fail-closed on empty rule set" yes "coverage LOST"
printf '{not json' > "$T/junk.json"
run "$T/junk.json"; echo "$OUT"
check "fail-closed on unparseable rule set" yes "RULE SET USABLE? NO"

echo "== 5. policy-table hygiene =="
printf '%s\t%s\t%s\t%s\n' "$T_FIX" "*" "x" "too broad" > "$T/allow2.txt"
printf '%s\t%s\t%s\t%s\n' "no_such_rule_glob_*" "sub/*.log" "x" "stale" >> "$T/allow2.txt"
printf 'echo %s\n' "$T_FIX_LIT" > "$T/root/sub/ci3.log"
run "$T/rules.json" "$T/allow2.txt" "$T/base2.json"; echo "$OUT"
check "catch-all glob refused" yes "catch-all path glob refused"
check "stale id-glob warned" yes "matches no rule in the current set"
check "refused glob => hits alert" yes "RULE $T_FIX"

echo "== 6. a finding is never delivered as a crash =="
run "$T/missing.json"; check_no_literal "fail-closed output is literal-free"
case "$ERR" in *Traceback*) echo "FAIL traceback on the fail-closed path"; FAIL=1 ;;
  *) echo "PASS no traceback on the fail-closed path" ;; esac

rm -rf "$T"
[ "$FAIL" -eq 0 ] && { echo "ALL PASS"; exit 0; } || { echo "FAILURES"; exit 1; }
