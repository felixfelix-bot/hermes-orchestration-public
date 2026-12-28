#!/usr/bin/env bash
# One-shot prompt against the local llama-server (OpenAI-compatible /v1).
#
# Usage: scripts/fleet/local_llm_ask.sh "prompt" [max_tokens]
# Env:   LLAMACPP_URL (default http://127.0.0.1:8080)
#
# Prints the answer on stdout and the decode rate on stderr.
set -euo pipefail

URL="${LLAMACPP_URL:-http://127.0.0.1:8080}"
PROMPT="${1:-}"
MAX="${2:-512}"

if [ -z "$PROMPT" ]; then
  echo "usage: $(basename "$0") \"prompt\" [max_tokens]" >&2
  exit 2
fi

python3 - "$URL" "$MAX" "$PROMPT" <<'PY'
import json
import sys
import urllib.request

url, max_tokens, prompt = sys.argv[1], int(sys.argv[2]), sys.argv[3]
body = json.dumps(
    {
        "model": "local",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": False,
    }
).encode()
req = urllib.request.Request(
    url.rstrip("/") + "/v1/chat/completions",
    data=body,
    headers={"Content-Type": "application/json", "Authorization": "Bearer local"},
)
with urllib.request.urlopen(req, timeout=1800) as resp:
    data = json.load(resp)

choices = data.get("choices") or [{}]
message = choices[0].get("message") or {}
print((message.get("content") or "").strip())

timings = data.get("timings") or {}
if timings:
    print(
        "--- %.1f tok/s (%s tokens) ---"
        % (
            timings.get("predicted_per_second", 0) or 0,
            timings.get("predicted_n", (data.get("usage") or {}).get("completion_tokens", "?")),
        ),
        file=sys.stderr,
    )
PY
