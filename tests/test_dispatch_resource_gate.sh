#!/usr/bin/env bash
# test_dispatch_resource_gate.sh — Unit tests for dispatch_resource_gate.sh
#
# Uses bash built-in test framework (no external deps).
# Run: bash test_dispatch_resource_gate.sh
#
# All tests run in an isolated temp dir to avoid polluting real state.
# Tests use --dry-run to avoid actually dispatching workers.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$SCRIPT_DIR/../scripts/dispatch_resource_gate.sh"
PASS=0
FAIL=0
SKIP=0
TMPDIR_BASE=""

# ── Test helpers ─────────────────────────────────────────────────────────────

setup() {
    TMPDIR_BASE="$(mktemp -d)"
    export HOME="$TMPDIR_BASE/fake_home"
    mkdir -p "$HOME/.hermes/config" "$HOME/.hermes/state" "$HOME/.hermes/logs"
}

teardown() {
    [ -n "$TMPDIR_BASE" ] && rm -rf "$TMPDIR_BASE"
}

assert_exit() {
    local expected="$1" label="$2"
    shift 2
    bash "$SCRIPT" "$@" > /dev/null 2>&1
    local rc=$?
    if [ "$rc" -eq "$expected" ]; then
        echo "  PASS: $label (exit=$rc)"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $label (expected exit=$expected, got=$rc)"
        FAIL=$((FAIL + 1))
    fi
}

assert_contains() {
    local label="$1" pattern="$2"
    shift 2
    local output
    output="$(bash "$SCRIPT" "$@" 2>&1 || true)"
    if echo "$output" | grep -q "$pattern"; then
        echo "  PASS: $label"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $label (output did not contain '$pattern')"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
}

assert_json_field() {
    local label="$1" field="$2" expected="$3"
    shift 3
    local output val
    output="$(bash "$SCRIPT" "$@" 2>&1 || true)"
    val="$(echo "$output" | python3 -c "import json,sys; print(json.load(sys.stdin).get('$field',''))" 2>/dev/null)"
    if [ "$val" = "$expected" ]; then
        echo "  PASS: $label ($field=$expected)"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $label (expected $field=$expected, got=$val)"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
}

# ── Tests ─────────────────────────────────────────────────────────────────────

configure_healthy() {
    # Raise thresholds so host load does not interfere with tests expecting OK.
    cat > "$HOME/.hermes/config/dispatch_resource_gate.conf" <<EOF
MIN_RAM_MB=1
MAX_LOAD_RATIO=9999.0
MIN_DISK_GB=1
MAX_WORKERS_TOTAL=999
EOF
}

# Test 1: --dry-run on a healthy system should exit 0
test_dry_run_healthy() {
    echo "Test 1: dry-run on healthy system"
    setup
    configure_healthy
    assert_exit 0 "dry-run exits 0 on healthy system" --dry-run
    teardown
}

# Test 2: --dry-run should print OK or status, not BLOCKED (on healthy host)
test_dry_run_output_ok() {
    echo "Test 2: dry-run output contains OK"
    setup
    configure_healthy
    assert_contains "dry-run produces status line" "OK" --dry-run
    teardown
}

# Test 3: --json output should produce valid JSON
test_json_output() {
    echo "Test 3: JSON output is valid JSON"
    setup
    configure_healthy
    local output
    output="$(bash "$SCRIPT" --json --dry-run 2>/dev/null || true)"
    if echo "$output" | python3 -c "import json,sys; json.load(sys.stdin)" 2>/dev/null; then
        echo "  PASS: JSON output is valid"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: JSON output is not valid JSON"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 4: --json output should contain numeric system values
test_json_has_system_key() {
    echo "Test 4: JSON has system key"
    setup
    configure_healthy
    local output
    output="$(bash "$SCRIPT" --json --dry-run 2>/dev/null || true)"
    local val
    val="$(echo "$output" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['system']['ram_avail_mb'])" 2>/dev/null)"
    if [ -n "$val" ] && [ "$val" -gt 0 ] 2>/dev/null; then
        echo "  PASS: system.ram_avail_mb = $val"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: system.ram_avail_mb not found or zero"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 5: --verbose output should contain section headers
test_verbose_output() {
    echo "Test 5: verbose output has sections"
    setup
    configure_healthy
    assert_contains "verbose has System Resources" "=== System Resources ===" --verbose --dry-run
    teardown
}

# Test 6: Config file is read correctly
test_config_override() {
    echo "Test 6: config override MIN_RAM_MB"
    setup
    configure_healthy
    echo "MIN_RAM_MB=999999" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    assert_contains "config override causes BLOCKED from RAM" "BLOCKED\|RAM_LOW" --dry-run
    teardown
}

# Test 7: Config file with custom max workers
test_config_max_workers() {
    echo "Test 7: config override MAX_WORKERS_TOTAL"
    setup
    configure_healthy
    echo "MAX_WORKERS_TOTAL=999" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    assert_contains "high max workers avoids AT_CAPACITY" "OK" --dry-run
    teardown
}

# Test 8: --set-friend writes config and exits 0
test_set_friend_config() {
    echo "Test 8: set-friend config"
    setup
    assert_exit 0 "set-friend exits 0" --set-friend testalice --max-workers 5 --max-ram 3000
    # Verify config file was written
    if grep -q "FRIEND_testalice_MAX_WORKERS=5" "$HOME/.hermes/config/dispatch_resource_gate.conf"; then
        echo "  PASS: friend config written"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: friend config not written"
        FAIL=$((FAIL + 1))
    fi
    if grep -q "FRIEND_testalice_MAX_RAM_MB=3000" "$HOME/.hermes/config/dispatch_resource_gate.conf"; then
        echo "  PASS: friend RAM config written"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: friend RAM config not written"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 9: --set-friend creates state entry
test_set_friend_state() {
    echo "Test 9: set-friend creates state entry"
    setup
    bash "$SCRIPT" --set-friend testbob --max-workers 2 --max-ram 1000 > /dev/null 2>&1
    if python3 -c "import json; d=json.load(open('$HOME/.hermes/state/friend_resources.json')); assert 'testbob' in d" 2>/dev/null; then
        echo "  PASS: friend state entry created"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: friend state entry not created"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 10: --friend checks a specific friend (should pass for new friend with 0 workers)
test_check_specific_friend() {
    echo "Test 10: check specific friend"
    setup
    bash "$SCRIPT" --set-friend testcarol --max-workers 3 --max-ram 2000 > /dev/null 2>&1
    assert_contains "friend check shows worker count" "workers=" --verbose --dry-run --friend testcarol
    teardown
}

# Test 11: Unknown arg causes exit 2
test_unknown_arg() {
    echo "Test 11: unknown arg exits 2"
    setup
    assert_exit 2 "unknown arg exits 2" --bogus-arg
    teardown
}

# Test 12: --help should exit 0 and show usage
test_help() {
    echo "Test 12: help exits 0"
    setup
    assert_exit 0 "--help exits 0" --help
    teardown
}

# Test 13: Friend state file is initialized as JSON object
test_state_init() {
    echo "Test 13: friend state file initialized"
    setup
    bash "$SCRIPT" --dry-run > /dev/null 2>&1
    if python3 -c "import json; json.load(open('$HOME/.hermes/state/friend_resources.json'))" 2>/dev/null; then
        echo "  PASS: state file is valid JSON"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: state file not valid JSON"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 14: Disk check works (returns non-empty)
test_disk_check() {
    echo "Test 14: disk check returns value"
    setup
    configure_healthy
    local output
    output="$(bash "$SCRIPT" --json --dry-run 2>/dev/null || true)"
    local val
    val="$(echo "$output" | python3 -c "import json,sys; print(json.load(sys.stdin)['system']['disk_free_gb'])" 2>/dev/null)"
    if [ -n "$val" ] && [ "$val" -ge 0 ] 2>/dev/null; then
        echo "  PASS: disk_free_gb = $val"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: disk_free_gb not found"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 15: JSON output contains safe field
test_json_safe_field() {
    echo "Test 15: JSON has safe field"
    setup
    configure_healthy
    local output
    output="$(bash "$SCRIPT" --json --dry-run 2>/dev/null || true)"
    local val
    val="$(echo "$output" | python3 -c "import json,sys; print(json.load(sys.stdin).get('safe', 'MISSING'))" 2>/dev/null)"
    if [ "$val" = "True" ] || [ "$val" = "False" ]; then
        echo "  PASS: safe=$val"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: safe field missing or wrong: $val"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# ── Regression tests (t_1febf31b follow-up, 2026-09-19) ──────────────────────
# Three defects in the first published cut of the gate:
#   1. the per-friend path flooded stderr with /proc/<pid>/environ
#      "Permission denied" (one line per unreadable process on the host)
#   2. exit code 3 ("per-friend limit exceeded") documented in the header was
#      never returned — every block exited 1
#   3. --json always reported "friends": {} so no scripted consumer could see
#      the per-friend accounting the gate exists to provide

# Test 16: friend limit exceeded must exit 3 (header contract), not 1
test_friend_limit_exit_3() {
    echo "Test 16: friend limit exceeded exits 3"
    setup
    configure_healthy
    echo "FRIEND_dave_MAX_WORKERS=0" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    assert_exit 3 "friend limit exceeded exits 3" --dry-run --friend dave
    teardown
}

# Test 17: a system failure still wins over a friend limit (exit 1, not 3)
test_system_failure_exit_1() {
    echo "Test 17: system failure exits 1 even with a friend limit"
    setup
    configure_healthy
    echo "MIN_RAM_MB=999999999" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    echo "FRIEND_dave_MAX_WORKERS=0" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    assert_exit 1 "system failure takes precedence (exit 1)" --dry-run --friend dave
    teardown
}

# Test 18: --json exposes the accounting for a checked friend
test_json_friends_accounting() {
    echo "Test 18: JSON exposes per-friend accounting"
    setup
    configure_healthy
    echo "FRIEND_erin_MAX_WORKERS=4" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    echo "FRIEND_erin_MAX_RAM_MB=1500" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    local output val
    output="$(bash "$SCRIPT" --json --dry-run --friend erin 2>/dev/null || true)"
    val="$(echo "$output" | python3 -c "
import json, sys
e = (json.load(sys.stdin).get('friends') or {}).get('erin')
print('MISSING' if e is None else '%s/%s/%s/%s' % (e.get('ok'), e.get('workers'), e.get('max_workers'), e.get('max_ram_mb')))
" 2>/dev/null)"
    if [ "$val" = "True/0/4/1500" ]; then
        echo "  PASS: friends.erin = $val"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: friends.erin = $val (expected True/0/4/1500)"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 19: a blocked friend is reported as ok=false with its reasons in --json
test_json_friend_blocked_reasons() {
    echo "Test 19: JSON reports a blocked friend with reasons"
    setup
    configure_healthy
    echo "FRIEND_gina_MAX_WORKERS=0" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    local output val
    output="$(bash "$SCRIPT" --json --dry-run --friend gina 2>/dev/null || true)"
    val="$(echo "$output" | python3 -c "
import json, sys
g = (json.load(sys.stdin).get('friends') or {}).get('gina')
print('MISSING' if g is None else '%s/%s' % (g.get('ok'), bool(g.get('reasons'))))
" 2>/dev/null)"
    if [ "$val" = "False/True" ]; then
        echo "  PASS: friends.gina ok=False with reasons"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: friends.gina = $val (expected False/True)"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 20: the per-friend path must not spill /proc read errors to stderr
# (regression: one "Permission denied" line per unreadable /proc/<pid>/environ,
#  measured 240+ lines on a 250-process host)
test_per_friend_path_is_quiet() {
    echo "Test 20: per-friend path is quiet on stderr"
    setup
    configure_healthy
    echo "FRIEND_frank_MAX_WORKERS=2" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    bash "$SCRIPT" --dry-run --friend frank > /dev/null 2> "$TMPDIR_BASE/stderr.txt" || true
    local noise
    noise="$(grep -c -E 'Permission denied|No such file' "$TMPDIR_BASE/stderr.txt" 2>/dev/null || true)"
    if [ "${noise:-0}" -eq 0 ]; then
        echo "  PASS: no /proc noise on stderr"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: $noise /proc error line(s) on stderr"
        head -3 "$TMPDIR_BASE/stderr.txt" | sed 's/^/    /'
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 21: the default (no --friend) sweep must include friends that are
# declared only in the config file — the header documents that file as THE
# configuration surface, but friend_list() only read the state file, so a
# config-only friend was silently never accounted for.
test_all_friends_includes_config_only() {
    echo "Test 21: all-friends sweep includes config-only friends"
    setup
    configure_healthy
    echo "FRIEND_cfgonly_MAX_WORKERS=0" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    local output val
    output="$(bash "$SCRIPT" --json --dry-run 2>/dev/null || true)"
    val="$(echo "$output" | python3 -c "
import json, sys
print('MISSING' if not (json.load(sys.stdin).get('friends') or {}).get('cfgonly') else 'PRESENT')
" 2>/dev/null)"
    if [ "$val" = "PRESENT" ]; then
        echo "  PASS: config-only friend is accounted for"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: config-only friend absent from the sweep ($val)"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# Test 22: the config-only friend's limit must actually block the sweep (exit 3)
test_config_only_friend_blocks() {
    echo "Test 22: config-only friend limit blocks with exit 3"
    setup
    configure_healthy
    echo "FRIEND_cfgonly_MAX_WORKERS=0" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    assert_exit 3 "config-only friend limit blocks the sweep" --dry-run
    teardown
}

# ── Provider-capacity gate (2026-09-20) ──────────────────────────────────────
# When no provider is healthy in the live probe there is nothing a spawned
# worker could use, so the tick is blocked. Fail open on a missing probe.

write_probe() {  # write_probe <healthy:true|false>
    mkdir -p "$HOME/.hermes/bot"
    python3 - "$@" <<'PY' > "$HOME/.hermes/bot/provider_probe.json"
import json, sys, time
healthy = sys.argv[1] == "true"
now = time.time()
print(json.dumps({f"p{i}": {"healthy": healthy, "ts": now} for i in range(3)}))
PY
}

# Test 23: all-unhealthy probe blocks the tick (exit 1 + reason)
test_provider_gate_blocks_all_unhealthy() {
    echo "Test 23: all-unhealthy provider probe blocks"
    setup
    configure_healthy
    write_probe false
    assert_exit 1 "unhealthy providers exit 1" --dry-run
    assert_contains "reason names the provider gate" "PROVIDERS_EXHAUSTED" --dry-run
    teardown
}

# Test 24: a single healthy provider is enough to dispatch
test_provider_gate_allows_healthy() {
    echo "Test 24: healthy provider probe allows dispatch"
    setup
    configure_healthy
    write_probe true
    assert_exit 0 "healthy providers exit 0" --dry-run
    teardown
}

# Test 25: PROVIDER_GATE=0 ignores the probe entirely
test_provider_gate_disable() {
    echo "Test 25: PROVIDER_GATE=0 ignores the probe"
    setup
    configure_healthy
    write_probe false
    echo "PROVIDER_GATE=0" >> "$HOME/.hermes/config/dispatch_resource_gate.conf"
    assert_exit 0 "disabled provider gate exits 0" --dry-run
    teardown
}

# Test 26: the worker counter must be a clean integer (pipefail regression:
# `pgrep | wc -l || echo 0` emitted "0\n0" and broke `[ "$n" -ge ... ]`)
test_zero_workers_is_numeric() {
    echo "Test 26: worker counter stays a clean integer"
    setup
    configure_healthy
    local output val
    output="$(bash "$SCRIPT" --json --dry-run 2>/dev/null || true)"
    val="$(echo "$output" | python3 -c "import json,sys; print(json.load(sys.stdin)['system']['total_workers'])" 2>/dev/null)"
    if printf '%s' "$val" | grep -qE '^[0-9]+$'; then
        echo "  PASS: total_workers=$val (clean integer)"
        PASS=$((PASS + 1))
    else
        echo "  FAIL: total_workers='$val' (expected a single integer)"
        echo "    output: $output"
        FAIL=$((FAIL + 1))
    fi
    teardown
}

# ── Run all tests ─────────────────────────────────────────────────────────────

echo "============================================"
echo "  dispatch_resource_gate.sh — Unit Tests"
echo "============================================"
echo

test_dry_run_healthy
test_dry_run_output_ok
test_json_output
test_json_has_system_key
test_verbose_output
test_config_override
test_config_max_workers
test_set_friend_config
test_set_friend_state
test_check_specific_friend
test_unknown_arg
test_help
test_state_init
test_disk_check
test_json_safe_field
test_friend_limit_exit_3
test_system_failure_exit_1
test_json_friends_accounting
test_json_friend_blocked_reasons
test_per_friend_path_is_quiet
test_all_friends_includes_config_only
test_config_only_friend_blocks
test_provider_gate_blocks_all_unhealthy
test_provider_gate_allows_healthy
test_provider_gate_disable
test_zero_workers_is_numeric

echo
echo "============================================"
echo "  Results: $PASS passed, $FAIL failed, $SKIP skipped"
echo "============================================"

if [ "$FAIL" -gt 0 ]; then
    exit 1
fi
exit 0