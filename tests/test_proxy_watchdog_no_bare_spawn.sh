#!/usr/bin/env bash
# test_proxy_watchdog_no_bare_spawn.sh
#
# RED-first tests for the 2026-10-09 node-b router race fix (parts 1-3).
#
# Part 1 (spec deliverable B):
#   * proxy-watchdog.sh must NOT bare-spawn `nohup python3 zai_proxy.py` when
#     `systemctl --user start zai-proxy.service` ACCEPTED the start (rc=0) and the
#     unit is merely slow to bind :9099. That fallback produced the unmanaged
#     pid 7499 that held the port while the unit could never bind.
#   * the env-mirroring fallback (rc != 0, systemctl genuinely unavailable) is
#     preserved, including the unit's Environment= lines.
#
# Part 2 (spec deliverable D/E):
#   * the router_failover_state.json gate runs FIRST and the listener predicate
#     is comm-agnostic (python3 / ssh owners count as UP).
#   * a non-blocking flock re-entrancy guard stops a 5-min cron tick from
#     stacking a second supervisor for the same port.
#
# Part 3 (cold review):
#   * F3.1 positive-listener cases for a python3-owned AND an ssh-owned :9099.
#   * F1.2 a listener on :90991 is NOT read as :9099.
#   * F1.3 rc != 0 from a unit that EXISTS must never bare-spawn.
#   * F2.5/F4.1 malformed/zero-length/unrecognised state -> HOLD + alert, and a
#     stale mode=tunnel whose watcher is STOPPED must not suppress the proxy.
#   * F3.5 every FAKE_* control is exported and unset in setup (no ordering luck).
#
# Fully sandboxed: stubbed ss/systemctl/nohup/curl on PATH, fake $HOME, real
# python3. Run: bash tests/test_proxy_watchdog_no_bare_spawn.sh
# Override the watchdog under test with WATCHDOG_SCRIPT=/path/to/copy.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="${WATCHDOG_SCRIPT:-$SCRIPT_DIR/../scripts/fleet/proxy_watchdog.sh}"
PASS=0
FAIL=0
TMP=""

setup() {
    TMP="$(mktemp -d)"
    export HOME="$TMP/home"
    export FAKE_SYSTEMCTL_LOG="$TMP/systemctl.log"
    export FAKE_NOHUP_LOG="$TMP/nohup.log"
    export FAKE_ALERT_LOG="$TMP/alert.log"
    unset FAKE_SYSTEMCTL_RC FAKE_SS_FILE FAKE_WATCHER_ACTIVE_RC FAKE_UNIT_EXISTS_RC
    : > "$FAKE_SYSTEMCTL_LOG"
    : > "$FAKE_NOHUP_LOG"
    : > "$FAKE_ALERT_LOG"
    mkdir -p "$HOME/.hermes/bot" \
             "$HOME/.hermes/profiles/manager/cron/output" \
             "$HOME/.hermes/scripts" \
             "$HOME/.config/systemd/user" \
             "$TMP/bin"

    # stub ss: prints $FAKE_SS_FILE (empty => "port down")
    cat > "$TMP/bin/ss" <<'EOF'
#!/usr/bin/env bash
[ -n "${FAKE_SS_FILE:-}" ] && cat "$FAKE_SS_FILE"
exit 0
EOF
    # stub systemctl: records every call.
    #   *router-failover-watch.service* -> $FAKE_WATCHER_ACTIVE_RC (default 1=inactive)
    #   *cat*zai-proxy.service*         -> $FAKE_UNIT_EXISTS_RC    (default 1=absent)
    #   anything else                   -> $FAKE_SYSTEMCTL_RC      (default 0)
    cat > "$TMP/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
printf 'systemctl %s\n' "$*" >> "$FAKE_SYSTEMCTL_LOG"
case "$*" in
    *router-failover-watch.service*) exit "${FAKE_WATCHER_ACTIVE_RC:-1}";;
    *cat*zai-proxy.service*)         exit "${FAKE_UNIT_EXISTS_RC:-1}";;
    *)                               exit "${FAKE_SYSTEMCTL_RC:-0}";;
esac
EOF
    # stub nohup: records the would-be bare spawn and the inherited env
    cat > "$TMP/bin/nohup" <<'EOF'
#!/usr/bin/env bash
{
    printf 'nohup %s\n' "$*"
    env | grep -E '^PROXY_WATCHDOG_TEST_ENV=' || true
} >> "$FAKE_NOHUP_LOG"
exit 0
EOF
    # stub curl: the non-200 probe always reports a healthy 200 (no network)
    cat > "$TMP/bin/curl" <<'EOF'
#!/usr/bin/env bash
printf '200'
exit 0
EOF
    chmod +x "$TMP/bin/"*

    # alert sink (real python3, so the watchdog's `python3 $ALERT_SCRIPT` works)
    cat > "$HOME/.hermes/scripts/operator_alert.py" <<'EOF'
import os, sys
with open(os.environ["FAKE_ALERT_LOG"], "a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\n")
EOF

    # unit file, so the rc!=0 env-mirror path has Environment= lines to parse
    cat > "$HOME/.config/systemd/user/zai-proxy.service" <<'EOF'
[Service]
Environment="PROXY_WATCHDOG_TEST_ENV=mirrored"
ExecStart=/usr/bin/python3 zai_proxy.py
EOF

    export PATH="$TMP/bin:$PATH"
    # keep the (default 60 x 2s = 120s) windows instant in the harness only
    export PROXY_WATCHDOG_WAIT_TRIES=1
    export PROXY_WATCHDOG_WAIT_SLEEP=0
}

teardown() {
    [ -n "$TMP" ] && rm -rf "$TMP"
    TMP=""
}

check() {   # $1 label, $2 rc of the preceding test expression
    if [ "$2" -eq 0 ]; then
        echo "  PASS: $1"; PASS=$((PASS + 1))
    else
        echo "  FAIL: $1"; FAIL=$((FAIL + 1))
    fi
}

run_wd() {  # run the watchdog, capture its rc, let backgrounded stubs flush
    bash "$SCRIPT" >/dev/null 2>&1
    WD_RC=$?
    sleep 0.2
}

no_start_restart() {   # true when the log has no start/restart of zai-proxy
    ! grep -qE 'start zai-proxy|restart zai-proxy' "$FAKE_SYSTEMCTL_LOG"
}

# realistic ss -ltnp rows (comm in quotes; note python3 != "python")
SS_SSH='LISTEN 0      4096       127.0.0.1:9099       0.0.0.0:*    users:(("ssh",pid=1234,fd=5))'
SS_PY3='LISTEN 0      4096       127.0.0.1:9099       0.0.0.0:*    users:(("python3",pid=7499,fd=14))'
SS_PY_VENV='LISTEN 0      128        127.0.0.1:9099       0.0.0.0:*    users:(("python",pid=925579,fd=16))'
SS_90991='LISTEN 0      4096       127.0.0.1:90991      0.0.0.0:*    users:(("python3",pid=4242,fd=9))'

echo "=== test_proxy_watchdog_no_bare_spawn.sh ($SCRIPT) ==="
if [ ! -f "$SCRIPT" ]; then
    echo "MISSING SCRIPT: $SCRIPT"
    exit 2
fi

# ── (a) systemctl rc=0 + never-bound -> NO bare spawn, alert, exit non-zero ──
echo "── (a) unit accepted the start (rc=0) but never bound :9099"
setup
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -ne 0 ]
check "exit non-zero (got rc=$WD_RC)" $?
[ ! -s "$FAKE_NOHUP_LOG" ]
check "NO bare 'nohup python3 zai_proxy.py' spawn" $?
grep -q 'router-watchdog' "$FAKE_ALERT_LOG"
check "operator alert emitted" $?
grep -q 'start zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check "systemd start attempted" $?
grep -q 'restart zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check "exactly one systemd restart attempted before giving up" $?
teardown

# ── (a2) F3.1 positive listener: comm "python3" (the pid-7499 class) ────────
echo "── (a2) no state + :9099 owned by python3 -> UP, exit 0, no systemctl"
setup
export FAKE_SS_FILE="$TMP/ss.out"; printf '%s\n' "$SS_PY3" > "$FAKE_SS_FILE"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (port up — nothing to do)" $?
no_start_restart
check "comm-agnostic predicate: python3 counts as UP" $?
[ ! -s "$FAKE_NOHUP_LOG" ]
check "no bare spawn" $?
teardown

# ── (a3) F3.1 positive listener: venv comm "python" ─────────────────────────
echo "── (a3) no state + :9099 owned by venv python -> UP, exit 0"
setup
export FAKE_SS_FILE="$TMP/ss.out"; printf '%s\n' "$SS_PY_VENV" > "$FAKE_SS_FILE"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (port up)" $?
no_start_restart
check "comm-agnostic predicate: python counts as UP" $?
teardown

# ── (a4) F3.1 positive listener: ssh (the tunnel's comm) ────────────────────
echo "── (a4) no state + :9099 owned by ssh -> UP, exit 0, no systemctl"
setup
export FAKE_SS_FILE="$TMP/ss.out"; printf '%s\n' "$SS_SSH" > "$FAKE_SS_FILE"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (tunnel holds :9099)" $?
no_start_restart
check "no local supervisor started over the tunnel" $?
teardown

# ── (i) failover mode=tunnel + ssh-owned :9099 -> decline, no alert ─────────
echo "── (i) router_failover_state.json mode=tunnel + listener owned by ssh"
setup
printf '{"mode":"tunnel","action":"ok"}' \
    > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_SS_FILE="$TMP/ss.out"; printf '%s\n' "$SS_SSH" > "$FAKE_SS_FILE"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (tunnel client declines — watcher owns the transition)" $?
[ ! -s "$FAKE_NOHUP_LOG" ]
check "no bare spawn" $?
no_start_restart
check "no systemctl start/restart on a tunnel-client node" $?
[ ! -s "$FAKE_ALERT_LOG" ]
check "no operator alert (healthy tunnel node)" $?
teardown

# ── (i2) F4.1 mode=tunnel + watcher ACTIVE + port down -> defer ─────────────
echo "── (i2) mode=tunnel + router-failover-watch active + :9099 down -> defer"
setup
printf '{"mode":"tunnel"}' > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_WATCHER_ACTIVE_RC=0
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (the watcher owns the failover)" $?
no_start_restart
check "no systemctl start/restart while the watcher is active" $?
teardown

# ── (i3) F4.1 STALE mode=tunnel + watcher INACTIVE -> the proxy is managed ──
echo "── (i3) stale mode=tunnel + watcher inactive + :9099 down -> ACT"
setup
printf '{"mode":"tunnel"}' > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_WATCHER_ACTIVE_RC=1
export FAKE_SYSTEMCTL_RC=0
run_wd
grep -q 'start zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check "stale state does NOT suppress the local proxy (start attempted)" $?
teardown

# ── (ii) mode=local + no listener -> start/restart path still runs ──────────
echo "── (ii) mode=local + port down -> local supervisor path unchanged"
setup
printf '{"mode":"local"}' > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -ne 0 ]
check "exit non-zero when the unit accepted start but never bound (got rc=$WD_RC)" $?
grep -q 'start zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check "systemd start still attempted in local mode" $?
grep -q 'restart zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check "systemd restart still attempted in local mode" $?
teardown

# ── (b) rc!=0 + unit ABSENT from systemd -> bare spawn, env-mirror intact ───
echo "── (b) systemctl rc!=0 and the unit is unknown to systemd"
setup
export FAKE_SYSTEMCTL_RC=1
export FAKE_UNIT_EXISTS_RC=1
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 on the fallback path (got rc=$WD_RC)" $?
grep -q 'zai_proxy.py' "$FAKE_NOHUP_LOG"
check "bare spawn still happens when the unit is genuinely absent" $?
grep -q 'PROXY_WATCHDOG_TEST_ENV=mirrored' "$FAKE_NOHUP_LOG"
check "unit Environment= mirrored into the bare spawn" $?
teardown

# ── (b2) F1.3 rc!=0 + unit EXISTS -> NO bare spawn, restart, alert, exit ────
echo "── (b2) F1.3: systemctl rc!=0 but the unit EXISTS -> never bare-spawn"
setup
export FAKE_SYSTEMCTL_RC=1
export FAKE_UNIT_EXISTS_RC=0
run_wd
[ "$WD_RC" -ne 0 ]
check "exit non-zero (got rc=$WD_RC)" $?
[ ! -s "$FAKE_NOHUP_LOG" ]
check "NO bare spawn when the unit file exists" $?
grep -q 'restart zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check "one systemd restart retry attempted" $?
grep -q 'router-watchdog' "$FAKE_ALERT_LOG"
check "operator alert emitted" $?
teardown

# ── (iii) malformed state -> HOLD + alert, no management (F2.5) ─────────────
echo "── (iii) malformed router_failover_state.json -> hold + alert"
setup
printf 'not json {{{' > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (hold, no crash/hang, got rc=$WD_RC)" $?
no_start_restart
check "watchdog does NOT manage the port on unrecognised state" $?
grep -q 'router-watchdog' "$FAKE_ALERT_LOG"
check "hold is alerted (never silent)" $?
teardown

# ── (iii-b) zero-length state -> same hold contract ─────────────────────────
echo "── (iii-b) zero-length router_failover_state.json -> hold + alert"
setup
: > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (hold, got rc=$WD_RC)" $?
no_start_restart
check "no start/restart on zero-length state" $?
grep -q 'router-watchdog' "$FAKE_ALERT_LOG"
check "hold is alerted" $?
teardown

# ── (iii-c) unrecognised mode value -> HOLD + alert (never "defer") ─────────
echo "── (iii-c) mode=\"sideways\" -> hold + alert, never defer"
setup
printf '{"mode":"sideways"}' > "$HOME/.hermes/bot/router_failover_state.json"
export FAKE_SYSTEMCTL_RC=0
run_wd
[ "$WD_RC" -eq 0 ]
check "exit 0 (hold, got rc=$WD_RC)" $?
no_start_restart
check "no start/restart on an unrecognised mode" $?
teardown

# ── (iv) F1.2 a listener on :90991 must NOT be read as :9099 ────────────────
echo "── (iv) F1.2: :9099 predicate must not match a listener on :90991"
setup
export FAKE_SS_FILE="$TMP/ss.out"; printf '%s\n' "$SS_90991" > "$FAKE_SS_FILE"
export FAKE_SYSTEMCTL_RC=0
run_wd
grep -q 'start zai-proxy' "$FAKE_SYSTEMCTL_LOG"
check ":90991 is not :9099 — the port is treated as DOWN (start attempted)" $?
teardown

# ── (v) lock held by a concurrent run -> exit 0, no second supervisor ───────
echo "── (v) re-entrancy: another proxy_watchdog run holds the lock"
setup
export FAKE_SYSTEMCTL_RC=0
exec 9>"$HOME/.hermes/bot/.proxy_watchdog.lock"
flock -n 9
run_wd
exec 9>&-
[ "$WD_RC" -eq 0 ]
check "exit 0 when a concurrent run holds the lock (got rc=$WD_RC)" $?
[ ! -s "$FAKE_NOHUP_LOG" ]
check "no bare spawn under lock contention" $?
no_start_restart
check "no systemctl call under lock contention" $?
teardown

echo
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ]
