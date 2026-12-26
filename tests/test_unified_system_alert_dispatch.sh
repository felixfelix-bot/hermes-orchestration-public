#!/usr/bin/env bash
# ============================================================================
# test_unified_system_alert_dispatch.sh — regression self-check for check_dispatch()
#
# BUG PINNED (2026-09-13):
#   check_dispatch() in unified-system-alert.sh ran
#       systemctl --user is-active hermes-dispatch
#   and raised DISPATCH|critical "daemon not active (status: inactive)" whenever
#   that DEPRECATED standalone unit was down. Task dispatch is resident inside
#   the long-lived gateway service (kanban.dispatch_in_gateway: true,
#   dispatch_interval_seconds: 60), so the unit is permanently inactive while
#   dispatch works fine — a recurring false-positive critical alert
#   (state DISPATCH last_alerted 1789240693).
#
# CONTRACT UNDER TEST (check_dispatch must satisfy all of these):
#   1. unit inactive + resident gateway process alive + recent claim -> NO alert
#   2. resident gateway process absent                               -> DISPATCH critical
#   3. resident alive + cards waiting + no claim/spawn >= stall win  -> DISPATCH high
#   3c. stale claim BUT a worker still heartbeating (spawns gated)    -> NO alert
#   3d. running card whose heartbeat went stale                       -> DISPATCH high
#   4. resident alive + cards waiting + recent claim                 -> NO alert
#   5. resident alive + NO cards waiting + stale claims              -> NO alert
#   6. no claim/spawn event at all + cards waiting                   -> DISPATCH high
#   7. GATE PAUSE line in the gateway log                            -> DISPATCH high PAUSED
#   7b. GATE PAUSE older than the lookback window                    -> NO alert
#   8. live end-to-end run of the script on this host                -> no DISPATCH critical
#
# Harvesting the check in isolation requires the script to be library-safe
# (main body behind a BASH_SOURCE guard); a script whose top-level body runs on
# source is reported as a failure, not silently skipped.
#
# The fixture env is exported BEFORE each source, because the script reads its
# USA_* knobs into constants at source time (production sets none of them).
#
# Usage: bash tests/test_unified_system_alert_dispatch.sh
# Exit 0 = all assertions pass. Exit 1 = at least one failure.
# ============================================================================
set -uo pipefail

SCRIPT="${USA_SCRIPT:-$HOME/.hermes/profiles/manager/scripts/unified-system-alert.sh}"
STALL_SECS="${USA_TEST_STALL_SECS:-900}"

PASS=0
FAIL=0
FAILED_NAMES=()

FIX="$(mktemp -d "${TMPDIR:-/tmp}/usa-dispatch-test.XXXXXX")"
cleanup() { rm -rf "$FIX"; }
trap cleanup EXIT

ok()   { PASS=$((PASS + 1)); printf '  PASS  %s\n' "$1"; }
bad()  { FAIL=$((FAIL + 1)); FAILED_NAMES+=("$1"); printf '  FAIL  %s\n' "$1"; }

# ── fixtures ────────────────────────────────────────────────────────────────

# build_board_db <db-path> <claim-age-secs|-1 for none> <ready-card-count> \
#                [running-heartbeat-age-secs|-1 for no running card]
build_board_db() {
  local db="$1" claim_age="$2" ready_count="$3" running_age="${4:--1}"
  mkdir -p "$(dirname "$db")"
  DB_PATH="$db" CLAIM_AGE="$claim_age" READY_COUNT="$ready_count" \
  RUNNING_AGE="$running_age" python3 - <<'PY'
import os, sqlite3, time
db = os.environ["DB_PATH"]
claim_age = int(os.environ["CLAIM_AGE"])
ready = int(os.environ["READY_COUNT"])
running_age = int(os.environ["RUNNING_AGE"])
if os.path.exists(db):
    os.unlink(db)
con = sqlite3.connect(db)
con.executescript("""
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, status TEXT NOT NULL,
  priority INTEGER DEFAULT 0, created_by TEXT, created_at INTEGER NOT NULL,
  started_at INTEGER, completed_at INTEGER, workspace_kind TEXT DEFAULT 'scratch',
  workspace_path TEXT, branch_name TEXT, claim_lock TEXT, claim_expires INTEGER,
  tenant TEXT, result TEXT, idempotency_key TEXT, consecutive_failures INTEGER DEFAULT 0,
  worker_pid INTEGER, last_failure_error TEXT, max_runtime_seconds INTEGER,
  last_heartbeat_at INTEGER, current_run_id INTEGER, urgency TEXT);
CREATE TABLE task_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL,
  PRIMARY KEY (parent_id, child_id));
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
  run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
""")
now = int(time.time())
for i in range(ready):
    con.execute("INSERT INTO tasks (id,title,status,created_at) VALUES (?,?,'ready',?)",
                (f"t_ready{i}", f"ready card {i}", now - 600))
con.execute("INSERT INTO tasks (id,title,status,created_at,completed_at) "
            "VALUES ('t_done','finished card','done',?,?)", (now - 7200, now - 1800))
if running_age >= 0:
    con.execute("INSERT INTO tasks (id,title,status,created_at,started_at,last_heartbeat_at) "
                "VALUES ('t_running','busy card','running',?,?,?)",
                (now - 3600, now - 3600, now - running_age))
if claim_age >= 0:
    con.execute("INSERT INTO task_events (task_id,kind,created_at) VALUES ('t_done','claimed',?)",
                (now - claim_age,))
    con.execute("INSERT INTO task_events (task_id,kind,created_at) VALUES ('t_done','spawned',?)",
                (now - claim_age,))
con.commit()
con.close()
PY
}

# write_gateway_log <path> <line-age-secs|-1 = empty file> <message>
write_gateway_log() {
  local path="$1" age="$2" msg="$3"
  mkdir -p "$(dirname "$path")"
  if [ "$age" -lt 0 ]; then
    : > "$path"
    return 0
  fi
  printf '%s INFO gateway.run: %s\n' \
    "$(date -d "@$(( $(date '+%s') - age ))" '+%Y-%m-%d %H:%M:%S,000')" "$msg" > "$path"
}

# write_ps_fixture <path> <include-resident:0|1>
write_ps_fixture() {
  local path="$1" include="$2"
  mkdir -p "$(dirname "$path")"
  {
    printf 'PID    CMD\n'
    printf '   1 /sbin/init\n'
    printf ' 900 /usr/bin/sshd\n'
    if [ "$include" = "1" ]; then
      printf ' 377903 /home/fleet/.hermes/hermes-agent/venv/bin/python -m hermes_cli.main gateway run\n'
    fi
    printf ' 4001 python3 /home/fleet/.hermes/bot/zai_proxy.py\n'
  } > "$path"
}

set_fixture_env() {
  local boards="$1" ps_fixture="$2" gw_log="$3"
  export USA_KANBAN_BOARDS_DIR="$boards"
  export USA_KANBAN_DEFAULT_DB="$FIX/no-such-default-board.db"
  export USA_PS_FIXTURE="$ps_fixture"
  export USA_GATEWAY_LOG="$gw_log"
  export USA_DISPATCH_STALL_SECS="$STALL_SECS"
  # The standalone unit is genuinely dead on this host; keeping it as the probe
  # target is what makes case 1 a faithful reproduction of the false positive.
  export USA_DISPATCH_UNIT="hermes-dispatch"
}

# run_case — sources the script under the current fixture env and prints the
# DISPATCH alerts it produces. Sourced in a subshell: the script snapshots its
# USA_* knobs at source time, so each case needs a fresh source.
run_case() {
  ( set +u
    ALERTS=()
    # shellcheck disable=SC1090
    source "$SCRIPT" >/dev/null 2>&1
    check_dispatch
    local a
    for a in "${ALERTS[@]}"; do
      case "$a" in
        DISPATCH\|*) printf '%s\n' "$a" ;;
      esac
    done ) 2>/dev/null
}

expect_no_dispatch() {
  local name="$1" out="$2"
  if [ -z "$out" ]; then
    ok "$name (no DISPATCH alert)"
  else
    bad "$name (unexpected DISPATCH alert: $out)"
  fi
}

expect_dispatch() {
  local name="$1" want_sev="$2" want_text="$3" out="$4"
  if [ -z "$out" ]; then
    bad "$name (expected a DISPATCH alert, got none)"
    return 0
  fi
  case "$out" in
    *"|$want_sev|"*) : ;;
    *) bad "$name (expected severity $want_sev, got: $out)"; return 0 ;;
  esac
  case "$out" in
    *"$want_text"*) ok "$name" ;;
    *) bad "$name (alert text lacks '$want_text': $out)" ;;
  esac
}

# ── 0. library safety ───────────────────────────────────────────────────────

printf '\n== unified-system-alert.sh :: check_dispatch regression ==\n'
printf 'script: %s\n' "$SCRIPT"

if [ ! -f "$SCRIPT" ]; then
  bad "script exists ($SCRIPT)"
  printf '\nRESULT: FAIL (%d failed)\n' "$FAIL"
  exit 1
fi

GUARD_OK=1
# A library-safe script prints the sentinel: the main body must not run on
# source, and in particular must not `exit` out of the sourcing shell.
GUARD_PROBE="$( ( set +u; # shellcheck disable=SC1090
                 source "$SCRIPT" >/dev/null 2>&1
                 if declare -F check_dispatch >/dev/null 2>&1; then echo LIB_OK; fi ) 2>/dev/null )"
if [ "$GUARD_PROBE" != "LIB_OK" ]; then
  GUARD_OK=0
fi

# ── 8. live end-to-end run (works before and after the fix) ─────────────────

live_run_has_critical_dispatch_alert() {
  local copy="$FIX/live/unified-system-alert.sh"
  mkdir -p "$FIX/live"
  sed "s#^STATE_FILE=.*#STATE_FILE=\"$FIX/live-state.json\"#" "$SCRIPT" > "$copy"
  local out
  out="$(cd "$FIX/live" && timeout 180 env \
      -u USA_KANBAN_BOARDS_DIR -u USA_KANBAN_DEFAULT_DB -u USA_PS_FIXTURE \
      -u USA_GATEWAY_LOG -u USA_DISPATCH_UNIT -u USA_DISPATCH_STALL_SECS \
      bash "$copy" 2>/dev/null)"
  printf '%s\n' "$out" > "$FIX/live-output.txt"
  if printf '%s\n' "$out" | grep -E 'DISPATCH' | grep -qE 'critical'; then
    printf '%s\n' "$out" | grep -E 'DISPATCH' >&2
    return 0
  fi
  return 1
}

printf '\n-- live end-to-end run (real host state, sandboxed state file) --\n'
if live_run_has_critical_dispatch_alert; then
  bad "live run: no DISPATCH critical alert on a healthy host (unit inactive + gateway dispatching)"
else
  ok "live run: no DISPATCH critical alert on a healthy host"
fi

if [ "$GUARD_OK" -eq 0 ]; then
  bad "script is library-safe (top-level body runs on source; check_dispatch cannot be tested in isolation)"
  printf '\nRESULT: FAIL (%d failed) — make the script library-safe first, then re-run\n' "$FAIL"
  exit 1
fi
ok "script is library-safe (sourcing defines check_dispatch without executing checks)"

printf '\n-- isolated check_dispatch cases --\n'

# case 1: unit inactive + resident process alive + recent claim -> NO alert
set_fixture_env "$FIX/c1/boards" "$FIX/c1/ps.txt" "$FIX/c1/gateway.log"
build_board_db "$FIX/c1/boards/fixture-board/kanban.db" 120 1
write_ps_fixture "$FIX/c1/ps.txt" 1
write_gateway_log "$FIX/c1/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=1 reclaimed=0 crashed=0"
expect_no_dispatch "case1 unit inactive + resident process + recent claim" "$(run_case)"

# case 2: resident process absent -> DISPATCH critical
set_fixture_env "$FIX/c2/boards" "$FIX/c2/ps.txt" "$FIX/c2/gateway.log"
build_board_db "$FIX/c2/boards/fixture-board/kanban.db" 120 1
write_ps_fixture "$FIX/c2/ps.txt" 0
write_gateway_log "$FIX/c2/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=1"
expect_dispatch "case2 resident process absent" "critical" "resident dispatcher NOT running" "$(run_case)"

# case 3: resident alive + waiting cards + stale claim + no live worker -> DISPATCH (stall)
set_fixture_env "$FIX/c3/boards" "$FIX/c3/ps.txt" "$FIX/c3/gateway.log"
build_board_db "$FIX/c3/boards/fixture-board/kanban.db" $((STALL_SECS + 900)) 2
write_ps_fixture "$FIX/c3/ps.txt" 1
write_gateway_log "$FIX/c3/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=0"
expect_dispatch "case3 stall: waiting cards, no claim, no live worker" "high" "no card claimed" "$(run_case)"

# case 3b: same staleness, but the gateway log corroborates with a stuck line
set_fixture_env "$FIX/c3b/boards" "$FIX/c3b/ps.txt" "$FIX/c3b/gateway.log"
build_board_db "$FIX/c3b/boards/fixture-board/kanban.db" $((STALL_SECS + 900)) 2
write_ps_fixture "$FIX/c3b/ps.txt" 1
write_gateway_log "$FIX/c3b/gateway.log" 60 "kanban dispatcher stuck: ready queue non-empty for 17 consecutive ticks but 0 workers spawned."
expect_dispatch "case3b stall alert carries the gateway stuck note" "high" "gateway: kanban dispatcher stuck" "$(run_case)"

# case 3c: spawn gating — stale claim but a worker is still heartbeating -> NO alert
set_fixture_env "$FIX/c3c/boards" "$FIX/c3c/ps.txt" "$FIX/c3c/gateway.log"
build_board_db "$FIX/c3c/boards/fixture-board/kanban.db" $((STALL_SECS + 900)) 5 60
write_ps_fixture "$FIX/c3c/ps.txt" 1
write_gateway_log "$FIX/c3c/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=0"
expect_no_dispatch "case3c saturation: live worker heartbeat while spawns are gated" "$(run_case)"

# case 3d: worker present but its heartbeat is stale -> DISPATCH (pipeline dead)
set_fixture_env "$FIX/c3d/boards" "$FIX/c3d/ps.txt" "$FIX/c3d/gateway.log"
build_board_db "$FIX/c3d/boards/fixture-board/kanban.db" $((STALL_SECS + 900)) 5 $((STALL_SECS + 600))
write_ps_fixture "$FIX/c3d/ps.txt" 1
write_gateway_log "$FIX/c3d/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=0"
expect_dispatch "case3d stall: worker heartbeat went stale" "high" "no live worker" "$(run_case)"

# case 4: resident alive + waiting cards + recent claim -> NO alert
set_fixture_env "$FIX/c4/boards" "$FIX/c4/ps.txt" "$FIX/c4/gateway.log"
build_board_db "$FIX/c4/boards/fixture-board/kanban.db" 300 3
write_ps_fixture "$FIX/c4/ps.txt" 1
write_gateway_log "$FIX/c4/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=2"
expect_no_dispatch "case4 recent claim while cards wait" "$(run_case)"

# case 5: resident alive + NO waiting cards + stale claim -> NO alert
set_fixture_env "$FIX/c5/boards" "$FIX/c5/ps.txt" "$FIX/c5/gateway.log"
build_board_db "$FIX/c5/boards/fixture-board/kanban.db" $((STALL_SECS * 4)) 0
write_ps_fixture "$FIX/c5/ps.txt" 1
write_gateway_log "$FIX/c5/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=0"
expect_no_dispatch "case5 idle board (nothing waiting) never alerts" "$(run_case)"

# case 6: no claim/spawn event ever recorded + waiting cards -> DISPATCH
set_fixture_env "$FIX/c6/boards" "$FIX/c6/ps.txt" "$FIX/c6/gateway.log"
build_board_db "$FIX/c6/boards/fixture-board/kanban.db" -1 1
write_ps_fixture "$FIX/c6/ps.txt" 1
write_gateway_log "$FIX/c6/gateway.log" 60 "kanban dispatcher [fixture-board]: spawned=0"
expect_dispatch "case6 no claim/spawn event recorded" "high" "no card claimed" "$(run_case)"

# case 7: GATE PAUSE in the gateway log -> DISPATCH high PAUSED
set_fixture_env "$FIX/c7/boards" "$FIX/c7/ps.txt" "$FIX/c7/gateway.log"
build_board_db "$FIX/c7/boards/fixture-board/kanban.db" 60 1
write_ps_fixture "$FIX/c7/ps.txt" 1
write_gateway_log "$FIX/c7/gateway.log" 90 "GATE PAUSE quota window exhausted - dispatcher paused"
expect_dispatch "case7 GATE PAUSE branch reads the gateway log" "high" "PAUSED" "$(run_case)"

# case 7b: stale GATE PAUSE (outside lookback) must NOT alert
set_fixture_env "$FIX/c7b/boards" "$FIX/c7b/ps.txt" "$FIX/c7b/gateway.log"
build_board_db "$FIX/c7b/boards/fixture-board/kanban.db" 60 1
write_ps_fixture "$FIX/c7b/ps.txt" 1
write_gateway_log "$FIX/c7b/gateway.log" 7200 "GATE PAUSE quota window exhausted - dispatcher paused"
expect_no_dispatch "case7b stale GATE PAUSE is ignored" "$(run_case)"

# ── summary ─────────────────────────────────────────────────────────────────

printf '\n== %d passed, %d failed ==\n' "$PASS" "$FAIL"
if [ "$FAIL" -gt 0 ]; then
  printf 'FAILED: %s\n' "${FAILED_NAMES[*]}"
  printf 'RESULT: FAIL\n'
  exit 1
fi
printf 'RESULT: PASS\n'
exit 0
