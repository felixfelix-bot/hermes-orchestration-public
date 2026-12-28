#!/usr/bin/env bash
# send-viz-signal.sh — Send viz plots to hermes-admin-setup via signal-cli JSON-RPC.
#
# Usage:
#   send-viz-signal.sh [--digest] [--plot NAME] [--message "text"]
#
# Modes:
#   (default)   Send all plots + ASCII summary table
#   --digest    Send price-bubbles + quota-heatmap + model-mix/by-lane + ASCII
#   --plot NAME Send a single named plot (price-bubbles|quota-heatmap|price-heatmap|headroom-weekly)
#   --message   Send TEXT ONLY (zero attachments) — used by the CATALOG DRIFT
#               ping and the viz-coverage alert; never carries (stale) plots.
#   --dry-run   Build the payload, print it to stdout, do NOT render and do NOT
#               transmit. For verification.
#
# signal-cli daemon v0.14.5 on 127.0.0.1:8080 supports attachments as local file paths.
#
# NOTE (viz-v2, 2026-10-08): price-envelope.png is dead (render_all never calls
# render_envelope) and price-heatmap.png cannot render (routing_profit has no
# rows after 2026-09-28) — both are dropped. price-bubbles.png is the measured
# replacement and was previously rendered but never sent.

set -euo pipefail
RPC_URL="${VIZ_RPC_URL:-http://[::1]:18081/api/v1/rpc}"
ACCOUNT="+18102940908"
GROUP_ID="V8tnIinI5Yh6wAqXj2vGa0PfJ27j6zHLgpeZJexODEA="
VIZ_DIR="$HOME/.hermes/viz"
LOG="$HOME/.hermes/viz/send.log"

# Build JSON-safe attachment array via python
build_payload() {
    local message="$1"; shift
    export SEND_VIZ_MSG="$message"
    export VIZ_RUN_EPOCH="${VIZ_RUN_EPOCH:-0}"
    # Only attach attachments that EXIST and are non-trivial. Without this a
    # failed/stale render still had its path attached (build_payload listed
    # paths unconditionally), so the digest could carry a chart from an older
    # DB or a previous run. Verified-fresh only.
    python3 -c "
import base64, json, os, sys
keep, dropped = [], []
# Fleet dashboards live in a published GENERATION dir reached via
# <viz>/current. Resolve through the pointer so the digest reads a complete
# generation and never a half-written one.
viz = os.path.dirname(os.path.abspath(sys.argv[1])) if len(sys.argv) > 1 else ''
cur = os.path.join(viz, 'current')
for p in sys.argv[1:]:
    try:
        base = os.path.basename(p)
        cand = os.path.join(cur, base) if base.startswith('fleet-') and os.path.isdir(cur) else p
        if os.path.isfile(cand) and os.path.getsize(cand) >= 20000:
            keep.append(cand)
        else:
            dropped.append(p)
    except OSError:
        dropped.append(p)
# Freshness: accept charts from the last 30 minutes. The hourly render and
# the 03:45 digest are separate cron jobs, so a 5-second window dropped every
# scheduled digest; 30 minutes still rejects a stale chart from a failed render.
floor = float(os.environ.get('VIZ_RUN_EPOCH') or 0) - 1800
if floor > 0:
    still = []
    for p in keep:
        try:
            if os.path.getmtime(p) < floor:
                dropped.append(p + ' (stale)')
            else:
                still.append(p)
        except OSError:
            dropped.append(p + ' (stat failed)')
    keep = still
if dropped:
    sys.stderr.write('send-viz-signal: skipping missing/undersized/stale: ' + ', '.join(dropped) + '\n')
b64 = []
for p in keep:
    try:
        with open(p, 'rb') as fh:
            b64.append(base64.b64encode(fh.read()).decode('ascii'))
    except OSError:
        pass
print(json.dumps({
    'jsonrpc': '2.0',
    'method': 'send',
    'params': {
        'account': '$ACCOUNT',
        'groupId': '$GROUP_ID',
        'message': os.environ.get('SEND_VIZ_MSG', ''),
        'base64_attachments': b64,
    },
    'id': 1,
}))
" "$@"
}

send() {
    local payload="$1"
    local resp
    resp=$(printf '%s' "$payload" | curl -g -s --max-time 60 -X POST "$RPC_URL" -H 'Host: 127.0.0.1:8080' -H 'Content-Type: application/json' --data-binary @- 2>&1) || {
        echo "ERROR: curl failed: $resp" | tee -a "$LOG"
        return 1
    }
    # Check for error in response
    if echo "$resp" | python3 -c "import json,sys; d=json.load(sys.stdin); sys.exit(0 if 'error' not in d else 1)" 2>/dev/null; then
        local ts; ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
        local sent_ts; sent_ts=$(echo "$resp" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('result',{}).get('timestamp','?'))" 2>/dev/null)
        echo "[$ts] OK sent ts=$sent_ts" | tee -a "$LOG"
    else
        echo "ERROR: signal-cli returned: $resp" | tee -a "$LOG"
        return 1
    fi
}

ASCII_FILE="$VIZ_DIR/ascii-summary.txt"
INSIGHTS_FILE="$VIZ_DIR/insights-strip.txt"
KANBAN_ASCII_FILE="$VIZ_DIR/kanban-ascii.txt"
DEFAULT_PLOTS=(
    "$VIZ_DIR/price-bubbles.png"
    "$VIZ_DIR/quota-heatmap.png"
    "$VIZ_DIR/headroom-weekly.png"
    "$VIZ_DIR/fleet-spend-patterns.png"
    "$VIZ_DIR/fleet-health.png"
)
DIGEST_PLOTS=(
    "$VIZ_DIR/price-bubbles.png"
    "$VIZ_DIR/quota-heatmap.png"
    "$VIZ_DIR/model-mix-7d.png"
    "$VIZ_DIR/model-by-lane.png"
    "$VIZ_DIR/fleet-spend-patterns.png"
    "$VIZ_DIR/fleet-health.png"
    "$VIZ_DIR/kev-decisions-7d.png"
    "$VIZ_DIR/kev-fallbacks-7d.png"
    "$VIZ_DIR/kev-coverage.png"
    "$VIZ_DIR/kev-cost-quality.png"
    "$VIZ_DIR/kev-confidence.png"
    "$VIZ_DIR/kev-backend-mix-7d.png"
    "$VIZ_DIR/kev-cache-hit-7d.png"
)
# Kanban fleet plots appended to the daily digest (see # hourly-kanban-viz).
KANBAN_DIGEST_PLOTS=(
    "$VIZ_DIR/kanban-burnup.png"
    "$VIZ_DIR/kanban-cost-per-task.png"
)

# args parse
MODE="all"
DRY_RUN=0
CUSTOM_MSG=""
PLOT_NAME=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --digest)  MODE="digest";  shift ;;
        --plot)    MODE="single"; PLOT_NAME="$2"; shift 2 ;;
        --message) MODE="message"; CUSTOM_MSG="$2"; shift 2 ;;
        --dry-run) DRY_RUN=1; shift ;;
        *)         shift ;;
    esac
done

# Trigger fresh render before sending (so plots reflect latest data).
# Skipped for --message (a text-only notification must not pay for a full
# render) and for --dry-run (verification must be side-effect free).
if [ "$DRY_RUN" = 0 ] && [ "$MODE" != "message" ]; then
    /bin/bash "$HOME/.hermes/bot/render_price_viz.sh" >> "$LOG" 2>&1 || true
    "$HOME/.hermes/hermes-agent/venv/bin/python" "$HOME/.hermes/bot/kanban_viz.py" >> "$LOG" 2>&1 || true
    # Fleet spend + routing-health dashboards. The renderer REFUSES a node-local
    # stub DB (non-negotiable MIN_ROWS floor) and exits non-zero rather than
    # publishing a 0.3%-sample chart. A refusal is correct behaviour, but it must
    # not be silent: on failure we DELETE any prior PNGs so the attach guard
    # cannot ship a stale chart, and we record a visible note in the digest.
    VIZ_FAIL_NOTE=""
    VIZ_RUN_EPOCH=$(date +%s)
    if ! "$HOME/.hermes/hermes-agent/venv/bin/python" "$HOME/.hermes/bot/fleet_spend_viz.py" >> "$LOG" 2>&1; then
        VIZ_FAIL_NOTE="⚠️ fleet dashboards not rendered this run (no authoritative DB or render error) — see $LOG"
        # Deletion is VERIFIED, not assumed: an undeletable stale PNG must be
        # reported, because the attach guard would otherwise still take it and
        # the operator would receive last week's chart with a "failed" note.
        for f in "$VIZ_DIR/fleet-spend-patterns.png" "$VIZ_DIR/fleet-health.png"; do
            if [ -e "$f" ] && ! rm -f "$f"; then
                VIZ_FAIL_NOTE="${VIZ_FAIL_NOTE}"$'\n'"‼️ could not remove stale $(basename "$f") — do not trust it"
                echo "send-viz-signal: $(date -Is) FAILED to remove stale $f" >> "$LOG"
            fi
        done
        echo "send-viz-signal: $(date -Is) fleet_spend_viz failed; stale PNGs cleared" >> "$LOG"
    fi
fi

# Read ASCII summary
ASCII=""
if [[ -f "$ASCII_FILE" ]]; then
    ASCII=$(cat "$ASCII_FILE")
fi

# Read V11 insights strip (triggered-only; empty when nothing fires).
INSIGHTS=""
if [[ -f "$INSIGHTS_FILE" ]]; then
    INSIGHTS=$(cat "$INSIGHTS_FILE")
fi

# Read kanban fleet ASCII (empty when kanban_viz hasn't produced it yet).
KANBAN_ASCII=""
if [[ -f "$KANBAN_ASCII_FILE" ]]; then
    KANBAN_ASCII=$(cat "$KANBAN_ASCII_FILE")
fi

case "$MODE" in
    all)
        MSG="${CUSTOM_MSG:-📊 Price Landscape Snapshot — $(date '+%H:%M %b %d %Z')}"
        [[ -n "$VIZ_FAIL_NOTE" ]] && MSG="${MSG}\n\n${VIZ_FAIL_NOTE}"
        MSG="${MSG}\n\n${ASCII}"
        # NEVER ship an over-budget body silently (measured 2026-10-15: a
        # 1,466-char table was cut off in transit after 4 of 16 lanes, and because
        # it is sorted ASCENDING by $/M the rows that vanished were the DEAREST —
        # exactly what the operator wanted to see). Over budget we say what was
        # dropped and why, instead of presenting a partial table as complete.
        #
        # BUDGET IS IN BYTES, NOT CHARACTERS (review HIGH): the transport limit is
        # a byte limit and this body carries UTF-8 emoji + box-drawing, so a
        # locale-dependent `wc -m` can pass a body that is over the byte limit.
        # Measured with `LC_ALL=C wc -c`; the constant is
        # price_viz.MESSAGE_BYTE_BUDGET so the tests pin the same number.
        #
        # FAIL CLOSED (review MEDIUM): if the constant cannot be read, the deployed
        # renderer and this sender disagree about the contract — that is a deploy
        # fault, not a reason to guess a number.
        # `|| true` is REQUIRED: the script runs `set -euo pipefail`, so a failing
        # python -c inside $() would kill us HERE — before the fail-closed check
        # below could run — and the operator would see a silent non-zero exit with
        # no explanation. Capturing the failure and testing for the empty result is
        # what actually makes the guard reachable.
        _budget=$("$HOME/.hermes/hermes-agent/venv/bin/python" -c \
            "import sys; sys.path.insert(0,'$HOME/.hermes/bot'); import price_viz as p; print(p.MESSAGE_BYTE_BUDGET)" 2>/dev/null || true)
        if [ -z "$_budget" ]; then
            # Print to BOTH stdout and the log: the log is deliver=local, so an
            # operator-facing refusal that only lands there is invisible. A
            # non-zero exit makes the cron runner surface it as "Cron failed".
            _err="⚠️ Price Landscape: cannot read MESSAGE_BYTE_BUDGET — the deployed price_viz is stale or missing, so the size contract is unknown. Refusing to send."
            echo "$_err"
            echo "$_err" >> "$LOG"
            exit 1
        fi
        _bytes=$(printf '%s' "$MSG" | LC_ALL=C wc -c)
        if [ "$_bytes" -gt "$_budget" ]; then
            # The refusal notice is itself BOUNDED and re-checked, and the
            # measurement must cover the WHOLE assembled message — including the
            # trailing pointer line. Measuring before appending that line left a
            # path where the refusal itself exceeded the budget and would be
            # truncated, defeating the fail-closed guarantee (review round 2).
            _notice="⚠️ Price Landscape: body is ${_bytes}B, over the ${_budget}B budget — refusing to send a TRUNCATED table (the dearest lanes would vanish first). First rows:"
            _tail=$'\n… full table: ~/.hermes/viz/ascii-summary.txt'
            _keep=$(printf '%s' "$ASCII" | head -n 12)
            MSG="${_notice}${_tail}"
            while :; do
                _n=$(printf '%s' "$MSG" | LC_ALL=C wc -c)
                [ "$_n" -le "$_budget" ] && break
                # shrink the excerpt; if it is already empty, the NOTICE itself is
                # too long for this budget, so drop the excerpt entirely and, as a
                # last resort, fall back to the notice alone (measured once more)
                if [ -n "$_keep" ]; then
                    _keep=$(printf '%s' "$_keep" | head -n -1)
                    MSG="${_notice}"$'\n\n'"${_keep}${_tail}"
                else
                    MSG="${_notice}"
                    _n=$(printf '%s' "$MSG" | LC_ALL=C wc -c)
                    [ "$_n" -le "$_budget" ] && break
                    # even the bare notice does not fit: send the shortest honest
                    # statement rather than something that will be cut in transit
                    MSG="⚠️ Price Landscape over budget (${_bytes}B > ${_budget}B) — refusing to send a truncated table."
                    break
                fi
            done
            # FINAL GUARANTEE (review round 3): the ladder above shrinks the
            # notice, but a small enough budget can still leave it over — so the
            # invariant "what we hand to the transport is <= budget" is enforced
            # here unconditionally, by hard-truncating byte-safely (UTF-8 aware,
            # so we never cut mid-codepoint and produce invalid UTF-8).
            _n=$(printf '%s' "$MSG" | LC_ALL=C wc -c)
            if [ "$_n" -gt "$_budget" ]; then
                MSG=$(printf '%s' "$MSG" | "$HOME/.hermes/hermes-agent/venv/bin/python" -c \
                    "import sys; b=int(sys.argv[1]); sys.stdout.write(sys.stdin.buffer.read()[:b].decode('utf-8','ignore'))" "$_budget")
            fi
        fi
        PAYLOAD=$(build_payload "$MSG" "${DEFAULT_PLOTS[@]}")
        ;;
    digest)
        # Prepend the V11 insights strip (triggered-only) to the digest body.
        DIGEST_BODY="${ASCII}"
        if [[ -n "$INSIGHTS" ]]; then
            DIGEST_BODY="🔎 Insights\n${INSIGHTS}\n\n${ASCII}"
        fi
        if [[ -n "$KANBAN_ASCII" ]]; then
            DIGEST_BODY="${DIGEST_BODY}\n\n${KANBAN_ASCII}"
        fi
        MSG="${CUSTOM_MSG:-📈 Daily Digest — $(date '+%Y-%m-%d')}"
        [[ -n "$VIZ_FAIL_NOTE" ]] && MSG="${MSG}\n\n${VIZ_FAIL_NOTE}"
        MSG="${MSG}\n\n${DIGEST_BODY}"
        PAYLOAD=$(build_payload "$MSG" "${DIGEST_PLOTS[@]}" "${KANBAN_DIGEST_PLOTS[@]}")
        ;;
    message)
        # Text-only notification (CATALOG DRIFT / viz-coverage). NO attachments.
        MSG="${CUSTOM_MSG:-📡 Hermes notification — $(date '+%H:%M %b %d %Z')}"
        PAYLOAD=$(build_payload "$MSG")
        ;;
    single)
        PLOT_PATH="$VIZ_DIR/${PLOT_NAME}.png"
        if [[ ! -f "$PLOT_PATH" ]]; then
            echo "ERROR: plot not found: $PLOT_PATH" | tee -a "$LOG"
            exit 1
        fi
        MSG="${CUSTOM_MSG:-📊 Plot: ${PLOT_NAME} — $(date '+%H:%M %b %d %Z')}"
        PAYLOAD=$(build_payload "$MSG" "$PLOT_PATH")
        ;;
esac

if [ "$DRY_RUN" = 1 ]; then
    printf '%s\n' "$PAYLOAD"
    exit 0
fi

PLOT_COUNT=$(printf '%s' "$PAYLOAD" | python3 -c "import json,sys; d=json.load(sys.stdin); print(len(d['params'].get('base64_attachments') or d['params'].get('attachments') or []))" 2>/dev/null || echo "?")
echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] Sending mode=$MODE plots=$PLOT_COUNT" | tee -a "$LOG"
send "$PAYLOAD"
