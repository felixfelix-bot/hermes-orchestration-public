#!/usr/bin/env bash
# bond_dashboard.sh — print/open the currently healthy Hermes Grafana URL.
#
# Reads ~/.hermes/bot/public_edge_route.json written by public_edge_canary.py.
# If the direct public edge is failing and a fallback target passed, prints the
# fallback. With no usable route it prints the working SSH-tunnel fallback
# command instead of hanging on the dead public path.
set -euo pipefail

BOT_DIR="${HERMES_BOT_DIR:-$HOME/.hermes/bot}"
ROUTE_FILE="$BOT_DIR/public_edge_route.json"
DASH_PATH="/d/hermes-fleet-health/hermes-fleet-health"
FALLBACK_COMMAND="ssh -N -L 3000:127.0.0.1:3000 node-c"

url=""
reason=""
if [ -f "$ROUTE_FILE" ]; then
  url="$(python3 - "$ROUTE_FILE" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    print("")
    raise SystemExit(0)
u = d.get("preferred_url") or ""
print(u if d.get("ok") and u else "")
PY
)"
  reason="$(python3 - "$ROUTE_FILE" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    print(d.get("reason") or "")
except Exception:
    print("")
PY
)"
fi

if [ -n "$url" ]; then
  # If the route points at the API path, show the browser dashboard path.
  case "$url" in
    *"/api/dashboards/uid/hermes-fleet-health")
      base="${url%/api/dashboards/uid/hermes-fleet-health}"
      url="$base$DASH_PATH"
      ;;
  esac
  echo "$url"
  if [ "${1:-}" = "--open" ] && command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$url" >/dev/null 2>&1 || true
  elif [ "${1:-}" = "--curl" ]; then
    exec curl -sS -m 10 -o /dev/null -w '%{http_code}\n' "$url"
  fi
  if [ -n "$reason" ]; then
    echo "route=$reason" >&2
  fi
  exit 0
fi

echo "No healthy public-edge target recorded (reason=${reason:-no-canary-state})." >&2
echo "Use the FIPS/SSH tunnel fallback:" >&2
echo "  $FALLBACK_COMMAND" >&2
echo "  then open: http://127.0.0.1:3000$DASH_PATH" >&2
exit 1
