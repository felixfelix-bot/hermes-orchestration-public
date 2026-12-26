#!/bin/bash
# Proxy watchdog — restart z.ai proxy if it dies.
#
# t_c8b7a852 (2026-09-09): a bare `nohup python3 zai_proxy.py` spawned an
# instance WITHOUT the systemd unit's Environment= set (OLLAMA_EXTRA_USAGE_
# ENABLED, quota pressure, dynamic rates) — the /quota server-truth tracker
# short-circuited and all ollama lanes froze at "included/0%" while
# a monthly-budget pool was server-side 100% exhausted
# (QUOTA_MODEL_DRIFT: /quota says headroom, live probe 429). Fix:
#   1. PREFER systemd (single supervisor, no bind races with the unit's
#      own Restart=always). Only if systemctl is unavailable / fails do we
#      spawn directly.
#   2. ANY direct spawn now exports the unit's Environment= lines, parsed
#      live from the unit file so the two can never drift apart.
#
# D-2026-10-09 (node-b stray-spawn / router race, spec router-race-fix): the
# "only if systemctl fails" rule above was NOT actually enforced — a slow bind
# after a SUCCESSFUL `systemctl --user start` ran the fallback anyway. That bare
# `nohup python3 zai_proxy.py` (plain python3, no unit env, parent dead ->
# reparented to systemd --user) became pid 7499, held 127.0.0.1:9099, and starved
# cw-router-tunnel.service (18k+ "Address already in use" lines). Fixes:
#   1. `rc` from `systemctl --user start` is captured. When rc == 0 the unit
#      exists and accepted the start, so the fallback must be unreachable.
#   2. rc == 0 and still no listener: wait 2 x 120 s (one restart in between),
#      then ALERT via operator_alert.py and exit 1. Never bare-spawn on a slow bind.
#
# D-2026-10-09b (part 2 — the 5-min bare-spawn loop, spec deliverable D): part 1
# gated the failover check INSIDE the port-down branch, so it only ran after the
# (weak) predicate said the port was down. Two consequences, measured live on
# node-b in ~/.hermes/profiles/manager/cron/output/proxy-watchdog.log (one bare
# spawn per cron tick, 5 min apart, 18,588 lines of proxy_stdout.log):
#   1. The predicate `grep ':9099.*"python"'` matched NOTHING. The ss `comm`
#      column depends on the interpreter/exec path — a venv proxy reports
#      `python`, a bare `python3 zai_proxy.py` reports `python3`, the tunnel's
#      forward reports `ssh` — so `grep -c` was 0 while `ss -ltnp` clearly showed
#      127.0.0.1:9099 users:(("python3",pid=7499,fd=14)). The watchdog believed
#      the port was down on every tick.
#   2. On a tunnel-CLIENT node (:9099 is owned by cw-router-tunnel.service, whose
#      listener is `ssh`) the local proxy must NEVER be started — no proxy-centric
#      predicate can or should match the tunnel. The failover gate therefore runs
#      FIRST and declines (log one line, exit 0) so no systemctl call, alert or
#      spawn can happen on a tunnel node.
#   3. The retry path can now run ~4 min while cron ticks every 5 min, so a
#      non-blocking flock re-entrancy guard stops two supervisors stacking on one
#      port; a second invocation exits 0 without spawning.
#
# D-2026-10-09c (part 3 — cold-review findings):
#   * F1.3: rc != 0 from a unit that EXISTS but failed to start took the bare
#     spawn (a NEW unmanaged, wrong-interpreter proxy = the pid-7499 class). Now
#     the unit is retried once and alerted; the direct spawn is reserved for
#     `systemctl --user cat` failing (unit genuinely absent).
#   * F1.2: the port match is anchored (`:9099` never matches `:90990-:90999`).
#   * F2.5/F4.1: the state parse contract is shared with router_failover_watch.py
#     — absent = standalone (manage the port); malformed / zero-length /
#     unrecognised mode = HOLD + alert (never "defer"); and a stale `mode=tunnel`
#     only defers while the watcher is ACTUALLY RUNNING, so a node whose watcher
#     was stopped/disarmed keeps its local proxy.
LOG=~/.hermes/profiles/manager/cron/output/proxy-watchdog.log
ALERT_SCRIPT=~/.hermes/scripts/operator_alert.py
FAILOVER_STATE=~/.hermes/bot/router_failover_state.json
WATCHER_UNIT=router-failover-watch.service
LOCK_FILE=~/.hermes/bot/.proxy_watchdog.lock
# Slow-bind windows. Defaults are the spec values (60 x 2 s = 120 s); they are
# overridable only so a test harness can exercise this path without a 4-min wait.
WAIT_TRIES=${PROXY_WATCHDOG_WAIT_TRIES:-60}
WAIT_SLEEP=${PROXY_WATCHDOG_WAIT_SLEEP:-2}

# FIPS shared-proxy follower guard (2026-10-12): this node forwards
# 127.0.0.1:9099 to a shared leader over the FIPS mesh; the forward (socat) owns
# the port. During a brief forward restart the comm-agnostic `listening`
# predicate is momentarily false, and a proxy-centric watchdog would start the
# local credential-less proxy and race the forward for :9099 -- breaking the
# shared proxy (node-f astra 503). When a forward is configured and this node is
# not itself sharing, it is a follower: decline.
if [ -s "$HOME/.config/router-forward.env" ] && \
   ! systemctl --user is-active --quiet router-share-forward.service 2>/dev/null; then
    echo "FIPS-forward follower (router-forward.env present, no share) -- watchdog declines at $(date)" >> "$LOG"
    exit 0
fi

# Comm-AGNOSTIC listener predicate: ANY listener bound to 9099 counts. `:9099`
# is anchored so a listener on :90991 is NOT read as :9099 (F1.2).
listening() { ss -tlnp 2>/dev/null | grep -qE 'LISTEN[[:space:]].*:9099([^0-9]|$)'; }

# Owner of 127.0.0.1:9099: tunnel|local|none|unknown. Mirrors the watcher's
# classify_owner: an exact argv0 (ssh/autossh/dbclient/dropbear) plus the exact
# `-L 127.0.0.1:9099:` spec — never a substring over the whole cmdline (F2.2).
# Indeterminate (no pid in the ss row, unreadable /proc, unknown forwarder) is
# reported as `unknown` and NEVER as `none`.
listener_owner() {
    local row pid cmd argv0
    row=$(ss -ltnp 2>/dev/null | awk '$1=="LISTEN" { p=$4; sub(/.*:/,"",p); if (p=="9099") { print; exit } }')
    [ -n "$row" ] || { printf 'none'; return; }
    pid=$(printf '%s' "$row" | sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' | head -1)
    [ -n "$pid" ] || { printf 'unknown'; return; }
    cmd=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null)
    [ -n "$cmd" ] || { printf 'unknown'; return; }
    argv0=${cmd%% *}; argv0=${argv0##*/}
    case "$argv0" in
        ssh|autossh|dbclient|dropbear|dropbearmulti)
            case "$cmd" in
                *"-L 127.0.0.1:9099:"*|*"-L127.0.0.1:9099:"*) printf 'tunnel'; return;;
                *) printf 'unknown'; return;;
            esac;;
    esac
    case "$cmd" in
        *zai_proxy*) printf 'local'; return;;
    esac
    printf 'unknown'
}

# Is the failover watcher actually managing this node right now?
watcher_active() { systemctl --user is-active --quiet "$WATCHER_UNIT" 2>/dev/null; }

mkdir -p ~/.hermes/bot 2>/dev/null

# ── (1) FAILOVER GATE — FIRST, before any listener/start logic ──────────────
# Shared parse contract with router_failover_watch.py._read_state():
#   * no state file      -> "" (standalone node: the watchdog manages the port)
#   * "tunnel" / "local" -> that mode
#   * anything else      -> "unknown" (malformed / zero-length / unrecognised)
FAILOVER_MODE=""
if [ -e "$FAILOVER_STATE" ]; then
    FAILOVER_MODE=$(python3 -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    m = d.get("mode") if isinstance(d, dict) else None
except Exception:
    m = None
print(m if m in ("tunnel", "local") else "unknown")
' "$FAILOVER_STATE" 2>/dev/null)
    [ -n "$FAILOVER_MODE" ] || FAILOVER_MODE=unknown
fi

# Malformed / unrecognised state: the watcher holds on exactly this signal, so
# the watchdog holds too (F2.5) — never "defer", never act on a guess.
if [ "$FAILOVER_MODE" = "unknown" ]; then
    echo "router_failover state unreadable/malformed/unrecognised — HOLDING (no action) at $(date)" >> "$LOG"
    python3 "$ALERT_SCRIPT" --topic router-watchdog --cooldown 3600 \
        --text "⚠️ router: $FAILOVER_STATE is malformed/unrecognised — holding (not managing :9099). Fix or remove the state file." \
        >> "$LOG" 2>&1
    exit 0
fi

PORT_OWNER=$(listener_owner)

# A tunnel holds :9099 -> never start the local proxy over it (F1.5/F4.1).
if [ "$PORT_OWNER" = "tunnel" ]; then
    echo "9099 owned by the tunnel — tunnel client; watchdog declines at $(date)" >> "$LOG"
    exit 0
fi

# mode=tunnel: the watcher owns every 9099 transition — but only while it is
# ACTUALLY RUNNING. A stale state file on a node whose watcher was stopped or
# disarmed (role 84 stops the service but leaves the file) must NOT suppress the
# local proxy: that is the "hub ledger went blind for hours" deadlock (F4.1).
if [ "$FAILOVER_MODE" = "tunnel" ]; then
    if watcher_active; then
        echo "router_failover mode=tunnel ($WATCHER_UNIT active) — tunnel client; watchdog declines at $(date)" >> "$LOG"
        exit 0
    fi
    echo "router_failover mode=tunnel but $WATCHER_UNIT inactive — stale state; managing :9099 locally at $(date)" >> "$LOG"
fi

# ── (2) RE-ENTRANCY GUARD — one supervisor per port ─────────────────────────
# The retry path below can run ~4 min while cron ticks every 5 min; without this
# a second tick would stack another supervisor on the same port. Non-blocking:
# exit 0 when the lock is already held. The fd-9 lock covers the whole body,
# including the sustained-non-200 path.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "proxy_watchdog already running (lock held) — declining at $(date)" >> "$LOG"
    exit 0
fi

if ! listening; then
    cd ~/.hermes/bot

    rc=0
    systemctl --user start zai-proxy.service >/dev/null 2>&1 || rc=$?
    if [ "$rc" -eq 0 ]; then
        # The unit EXISTS and ACCEPTED the start. The fallback bare spawn is
        # unreachable from here (that path produced the unmanaged pid 7499). The
        # proxy needs ~15 s to load its bridges before binding :9099
        # (observed live 2026-09-09: start 16:40:33 -> bind 16:40:47), so wait a
        # LONG window, allow exactly one restart, then ALERT and fail loudly.
        for _w in 1 2; do
            for _i in $(seq 1 "$WAIT_TRIES"); do
                sleep "$WAIT_SLEEP"
                if listening; then
                    echo "Proxy restarted via systemd at $(date)" >> "$LOG"
                    exit 0
                fi
            done
            [ "$_w" -eq 1 ] && systemctl --user restart zai-proxy.service >/dev/null 2>&1
        done
        python3 "$ALERT_SCRIPT" --topic router-watchdog --cooldown 3600 \
            --text "⚠️ router: zai-proxy.service accepted start (rc=0) but never bound :9099 after 2 waits + restart. Watchdog did NOT bare-spawn — inspect the unit." \
            >> "$LOG" 2>&1
        echo "Systemd start rc=0 but no listener after restart — alerted, no bare spawn at $(date)" >> "$LOG"
        exit 1
    fi

    # rc != 0. F1.3: `rc != 0` does NOT mean "systemctl is unavailable" — a unit
    # that EXISTS but fails to start (bind conflict with a stray, bad ExecStart,
    # transient user-dbus error) also returns non-zero. Bare-spawning there made
    # a NEW unmanaged, wrong-interpreter proxy (plain `python3`, not the unit
    # venv) = precisely the pid-7499 class. So: if systemd KNOWS the unit, never
    # spawn directly — retry once, then ALERT and exit.
    if systemctl --user cat zai-proxy.service >/dev/null 2>&1; then
        systemctl --user restart zai-proxy.service >/dev/null 2>&1
        for _i in $(seq 1 "$WAIT_TRIES"); do
            sleep "$WAIT_SLEEP"
            if listening; then
                echo "Proxy restarted via systemd restart (start rc=$rc) at $(date)" >> "$LOG"
                exit 0
            fi
        done
        python3 "$ALERT_SCRIPT" --topic router-watchdog --cooldown 3600 \
            --text "⚠️ router: zai-proxy.service EXISTS but start(rc=$rc)+restart never bound :9099. Watchdog did NOT bare-spawn — inspect the unit." \
            >> "$LOG" 2>&1
        echo "Unit exists but start rc=$rc then restart did not bind — alerted, no bare spawn at $(date)" >> "$LOG"
        exit 1
    fi

    # Unit genuinely absent from systemd: the ONLY path allowed to spawn
    # directly. Fallback: direct spawn WITH the unit's env (parse Environment=
    # lines live from the unit file — keep this the only env mirror).
    UNIT_FILE=~/.config/systemd/user/zai-proxy.service
    if [ -f "$UNIT_FILE" ]; then
        # shellcheck disable=SC2046
        export $(grep '^Environment=' "$UNIT_FILE" | sed 's/^Environment=//' | tr -d '"' | sed "s#%h#$HOME#g" | tr '\n' ' ')
    fi
    nohup python3 zai_proxy.py >> ~/.hermes/bot/proxy_stdout.log 2>&1 &
    echo "Proxy restarted via watchdog fallback (start rc=$rc, unit unknown to systemd) at $(date) (pid $!)" >> "$LOG"
fi

# ── Sustained non-200 (proxy ALIVE but stuck) ───────────────────────────────
# The port-down case above is a genuine crash (restart). A LIVE proxy returning
# non-200 is a *pricing/capacity* condition the router now self-heals (shared
# state, last-resort dialing, latch reset), so this ALERTS the operator instead
# of restarting — a restart cleared the latches but destroyed the diagnostic
# state and masked the real cause. Anti-flap: the alert helper rate-limits.
if listening; then
    STATE=~/.hermes/bot/.proxy_watchdog_non200_streak
    BODY=$(mktemp)
    code=$(curl -s -m 20 -o "$BODY" -w '%{http_code}' \
        http://127.0.0.1:9099/v1/chat/completions \
        -H 'Content-Type: application/json' \
        -d '{"model":"deepseek/deepseek-flash","messages":[{"role":"user","content":"ping"}],"max_tokens":4}' 2>/dev/null)
    if [ "$code" = "200" ]; then
        echo 0 > "$STATE"
    else
        n=$(cat "$STATE" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$STATE"
        if [ "$n" -ge 3 ]; then
            HINT=$(head -c 300 "$BODY" | tr -d '\n')
            python3 "$ALERT_SCRIPT" --topic router-watchdog --cooldown 3600 \
                --text "⚠️ router: $n consecutive non-200 (HTTP $code, port up). Self-heal expected — inspect the pool. body: $HINT" \
                >> "$LOG" 2>&1
            echo "Non-200 streak=$n code=$code — alerted (no restart) at $(date)" >> "$LOG"
            echo 0 > "$STATE"
        fi
    fi
    rm -f "$BODY"
fi
