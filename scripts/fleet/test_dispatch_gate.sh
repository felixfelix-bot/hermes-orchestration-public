#!/usr/bin/env bash
# Tests for the capacity-aware dispatch-gate (K1; renamed from zai-quota-gate R1).
#   can_dispatch=false (all lanes drained) -> BLOCK capacity (exit 1)
#   can_dispatch=true  (a lane has headroom) -> allow (exit 0)
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
GATE="$HERE/../engine/dispatch-gate.sh"
STUB="$(mktemp -d)/stub.py"
cat > "$STUB" <<'PY'
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
MODE = os.environ.get("STUB_MODE", "allow")
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith("/v1/models"):
            self._send({"data": [{"id": "deepseek/deepseek-flash"}]}); return
        if self.path.startswith("/v1/dispatch_gate"):
            if MODE == "block":
                self._send({"can_dispatch": False, "reason": "all lanes exhausted (capacity)",
                            "quota_state": {"friend": {"locked": True}}})
            elif MODE == "block_ceiling":
                self._send({"can_dispatch": False,
                            "reason": "price ceiling 12.0 > 2.0 per M",
                            "deliverable": False, "all_inf": False,
                            "price_ceiling_per_m": 2.0,
                            "effective_price_per_m": 12.0,
                            "quota_state": {"friend": {"locked": False}}})
            elif MODE == "block_hw":
                self._send({"can_dispatch": False,
                            "reason": "hardware unavailable: board present? no",
                            "hardware": {"required": "board", "available": False},
                            "quota_state": {"friend": {"locked": False}}})
            else:
                self._send({"can_dispatch": True, "reason": "sufficient headroom",
                            "quota_state": {"friend": {"locked": False}}})
            return
        self._send({}, 404)
    def do_POST(self):
        self._send({"choices": [{"message": {"content": "OK"}}]})
HTTPServer(("127.0.0.1", int(os.environ["STUB_PORT"])), H).serve_forever()
PY

run_case() {
  local mode="$1" expect="$2"
  local port=$(( (RANDOM % 20000) + 20000 ))
  STUB_MODE="$mode" STUB_PORT="$port" python3 "$STUB" &
  local sp=$!
  sleep 1
  local out rc
  out="$(ZAI_PROXY_URL="http://127.0.0.1:$port" bash "$GATE" 2>&1)"; rc=$?
  kill "$sp" 2>/dev/null
  if [ "$expect" != "allow" ] && [ "$rc" = "1" ] && echo "$out" | grep -q "BLOCK $expect"; then
    echo "PASS $mode -> BLOCK $expect"
  elif [ "$expect" = "allow" ] && [ "$rc" = "0" ]; then
    echo "PASS $mode -> allow (exit 0)"
  else
    echo "FAIL $mode (expect=$expect rc=$rc): $out"; return 1
  fi
}

fails=0
run_case block capacity || fails=$((fails+1))
run_case block_ceiling price-ceiling || fails=$((fails+1))
run_case block_hw hardware || fails=$((fails+1))
run_case allow allow || fails=$((fails+1))
[ "$fails" -eq 0 ] && echo "ALL PASS" || exit 1
