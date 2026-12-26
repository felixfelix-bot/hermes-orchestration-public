#!/usr/bin/env bash
# Tests for routstr-readiness-check.sh (Phase H false-regression fix).
#
#   * Gate1 PASS -> UNVERIFIED (not converged) must be SILENT (no REGRESSION).
#   * Gate1 PASS -> FAIL (scored bad verdict) must emit REGRESSION.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/routstr-readiness-check.sh"
REAL_PY="$(command -v python3)"
fails=0

mk_home() {
  local h="$1" health="$2" gate1_prev="$3"
  rm -rf "$h"; mkdir -p "$h/.hermes/bot/scripts" "$h/.hermes/venv/bin"
  ln -sf "$REAL_PY" "$h/.hermes/venv/bin/python3"
  printf 'import json\nprint(json.dumps(%s))\n' "$health" > "$h/.hermes/bot/kalman_health.py"
  echo "X-Priority" > "$h/.hermes/bot/zai_proxy.py"
  printf '{"status":"pass"}\n' > "$h/.hermes/bot/stress_test_results.json"
  printf '#!/bin/sh\n' > "$h/.hermes/bot/scripts/routstr_delist.py"; chmod +x "$h/.hermes/bot/scripts/routstr_delist.py"
  if [ "$gate1_prev" = "PASS" ]; then
    printf '{"all_pass": false, "gates": {"gate1":"PASS","gate2":"PASS","gate3":"PASS","gate4":"PASS"}, "passing":["gate1","gate2","gate3","gate4"]}\n' > "$h/.hermes/bot/routstr-readiness-state.json"
  else
    printf '{"all_pass": false, "gates": {"gate1":"UNVERIFIED","gate2":"PASS","gate3":"PASS","gate4":"PASS"}, "passing":["gate2","gate3","gate4"]}\n' > "$h/.hermes/bot/routstr-readiness-state.json"
  fi
}

check() {
  local name="$1" expect="$2" out="$3"
  if [ "$expect" = "silent" ]; then
    if [ -z "$out" ]; then echo "PASS $name"; else echo "FAIL $name (expected silent, got: $out)"; fails=$((fails+1)); fi
  else
    case "$out" in *"$expect"*) echo "PASS $name";; *) echo "FAIL $name (expected '$expect', got: $out)"; fails=$((fails+1));; esac
  fi
}

TMP="$(mktemp -d)"
INSUF='{"overall_verdict":"insufficient_data","mean_abs_pct_error":null,"keys":{"ours":{"samples":0},"friend":{"samples":0}}}'
BAD='{"overall_verdict":"unhealthy","mean_abs_pct_error":124.5,"keys":{"ours":{"samples":10},"friend":{"samples":10}}}'

# 1) PASS -> UNVERIFIED must be silent
mk_home "$TMP/h1" "$INSUF" PASS
out1="$(HOME="$TMP/h1" bash "$SCRIPT" 2>/dev/null)"
check "pass_to_unverified_is_silent" silent "$out1"

# 2) PASS -> FAIL must be a REGRESSION
mk_home "$TMP/h2" "$BAD" PASS
out2="$(HOME="$TMP/h2" bash "$SCRIPT" 2>/dev/null)"
check "pass_to_fail_is_regression" "REGRESSION" "$out2"

# 3) never-ready + still UNVERIFIED stays silent
mk_home "$TMP/h3" "$INSUF" UNVERIFIED
out3="$(HOME="$TMP/h3" bash "$SCRIPT" 2>/dev/null)"
check "never_ready_unverified_silent" silent "$out3"

rm -rf "$TMP"
[ "$fails" -eq 0 ] && echo "ALL PASS" || { echo "$fails FAILED"; exit 1; }
