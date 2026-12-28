#!/usr/bin/env bash
# render_price_viz.sh — refresh the authoritative usage ledger, then render.
#
# The live router/proxy and the real api_calls ledger are on node-f (since
# 2026-10-26). Cobrador's ~/.hermes/bot/zai_usage.db is a cache. Rendering the
# price/quota panels without refreshing it silently publishes stale numbers.
#
# Fail closed: when the pull fails verification, skip the render instead of
# attaching an old or stub chart to the digest.
set -u

BOT="${HERMES_BOT_DIR:-$HOME/.hermes/bot}"
PY="${HERMES_PY:-$HOME/.hermes/hermes-agent/venv/bin/python}"
SRC_HOST="${HERMES_USAGE_HOST:-node-f}"
SRC_DB="${HERMES_USAGE_DB:-/home/fleet/.hermes/bot/zai_usage.db}"
MIN_ROWS="${HERMES_USAGE_MIN_ROWS:-100000}"

"$PY" "$BOT/fetch_authoritative_usage.py" \
    --host "$SRC_HOST" --remote-db "$SRC_DB" \
    --dest "$BOT/zai_usage.db" --min-rows "$MIN_ROWS"
rc=$?
if [ "$rc" -ne 0 ]; then
    echo "[price-viz] ledger refresh failed (rc=$rc); skipping render" >&2
    exit "$rc"
fi

exec "$PY" "$BOT/price_viz.py"
