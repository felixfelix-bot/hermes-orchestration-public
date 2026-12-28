#!/usr/bin/env bash
# local_llm_verify.sh — read-back verification for the local-LLM lane.
#
# AGENTS.md gate 6: an IaC change is not done at "merged + tests green". The
# post-condition must be read back FROM THE NODE, never from a PLAY RECAP.
# This script performs that read-back. It never mutates anything.
#
# Supports both backends:
#   llamacpp  llama-server on http://127.0.0.1:8080 (/health, /completion)
#   ollama    Ollama on http://127.0.0.1:11434   (/api/ps, size_vram)
# Auto-detected unless --backend is given.
#
# Usage:
#   scripts/fleet/local_llm_verify.sh                  # verify this host
#   scripts/fleet/local_llm_verify.sh --host t14       # read back over ssh
#   scripts/fleet/local_llm_verify.sh --bench          # ollama: also measure tok/s
#   scripts/fleet/local_llm_verify.sh --backend ollama
#
# Exit 0 only when every check passes; 1 on any failure (fail-closed).
set -uo pipefail

MODEL="${MODEL:-inkling-2-mini:26b-a5b}"
BACKEND="${BACKEND:-auto}"
HOST=""
BENCH="${BENCH:-0}"
LLAMACPP_URL="${LLAMACPP_URL:-http://127.0.0.1:8080}"
REQUIRE_GPU="${REQUIRE_GPU:-0}"

while [ $# -gt 0 ]; do
  case "$1" in
    --host)    HOST="${2:-}"; shift 2 ;;
    --bench)   BENCH=1; shift ;;
    --backend) BACKEND="${2:-auto}"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# Re-exec on the remote host when --host was given.
if [ -n "$HOST" ]; then
  exec ssh -o BatchMode=yes "$HOST" \
    "MODEL='$MODEL' BACKEND='$BACKEND' BENCH='$BENCH' REQUIRE_GPU='$REQUIRE_GPU' bash -s" < "$0"
fi

fail=0
ok()  { printf '  PASS  %s\n' "$1"; }
bad() { printf '  FAIL  %s\n' "$1"; fail=1; }
warn() { printf '  WARN  %s\n' "$1"; }

echo "local-llm read-back verification"
echo "  host=$(hostname)  model=$MODEL"

if [ "$BACKEND" = "auto" ]; then
  if curl -fsS --max-time 3 "$LLAMACPP_URL/health" >/dev/null 2>&1; then
    BACKEND=llamacpp
  elif [ -x "${OLLAMA_BIN:-$(command -v ollama 2>/dev/null || true)}" ]; then
    BACKEND=ollama
  else
    BACKEND=none
  fi
fi

case "$BACKEND" in
  llamacpp)
    echo "  backend: llama.cpp"

    state="$(systemctl is-active llama-server 2>/dev/null || true)"
    if [ "$state" = "active" ]; then
      ok "llama-server is active"
    else
      bad "llama-server is '${state:-unknown}' (want 'active')"
    fi

    unit=/etc/systemd/system/llama-server.service
    if [ -r "$unit" ]; then
      ok "unit present: $unit"
      served="$(sed -n 's/.* -m \([^ ]*\).*/\1/p' "$unit" | head -1)"
      if [ -n "$served" ]; then
        MODEL="$(basename "$served")"
        echo "  model: $MODEL"
      fi
    else
      bad "unit missing or unreadable: $unit"
    fi

    if curl -fsS --max-time 5 "$LLAMACPP_URL/health" >/dev/null 2>&1; then
      ok "health endpoint responding"
    else
      bad "health endpoint not responding on $LLAMACPP_URL"
    fi

    resp="$(curl -fsS --max-time 900 "$LLAMACPP_URL/completion" \
      -H 'Content-Type: application/json' \
      -d '{"prompt":"Reply with one word.","n_predict":16,"stream":false}' \
      2>/dev/null || true)"
    if [ -z "$resp" ]; then
      bad "completion failed (no response)"
    else
      parsed="$(GEN_JSON="$resp" python3 - <<'PY'
import json, os, sys
try:
    d = json.loads(os.environ["GEN_JSON"])
except Exception:  # noqa: BLE001
    print("unparseable")
    sys.exit(0)
t = d.get("timings") or {}
print("predicted_per_second=%.1f prompt_per_second=%.1f"
      % (t.get("predicted_per_second", 0) or 0, t.get("prompt_per_second", 0) or 0))
PY
)"
      ok "completion: $parsed"
    fi

    log="$(journalctl -u llama-server --no-pager -n 400 2>/dev/null || true)"
    if [ -z "$log" ]; then
      warn "journal unreadable (run with sudo for the GPU-offload check)"
    elif printf '%s' "$log" | grep -qi 'vulkan'; then
      ok "Vulkan backend reported in the log"
    elif [ "${REQUIRE_GPU:-0}" = "1" ]; then
      bad "no Vulkan mention in the log — this host requires GPU offload"
    else
      warn "CPU-only (no Vulkan in the log; allowed because REQUIRE_GPU=0)"
    fi
    ;;

  ollama)
    echo "  backend: ollama"

    OLLAMA_BIN="${OLLAMA_BIN:-$(command -v ollama 2>/dev/null || true)}"
    if [ -z "$OLLAMA_BIN" ]; then
      bad "ollama is not installed"
    else
      ok "ollama binary present: $OLLAMA_BIN"
    fi

    state="$(systemctl is-active ollama 2>/dev/null || true)"
    if [ "$state" = "active" ]; then
      ok "ollama.service is active"
    else
      bad "ollama.service is '${state:-unknown}' (want 'active')"
    fi

    dropin=/etc/systemd/system/ollama.service.d/10-local-llm.conf
    if [ -r "$dropin" ]; then
      ok "drop-in readable: $dropin"
      if grep -q 'OLLAMA_VULKAN=1' "$dropin"; then
        ok "drop-in enables Vulkan"
      else
        bad "drop-in does not set OLLAMA_VULKAN=1"
      fi
      if grep -q 'OLLAMA_KV_CACHE_TYPE=q8_0' "$dropin"; then
        ok "drop-in sets q8_0 KV cache"
      else
        bad "drop-in does not set OLLAMA_KV_CACHE_TYPE=q8_0"
      fi
    else
      bad "drop-in missing or unreadable: $dropin (may need root)"
    fi

    api="$(curl -fsS --max-time 5 http://127.0.0.1:11434/api/ps 2>/dev/null || true)"
    if [ -z "$api" ]; then
      bad "Ollama API not responding on 127.0.0.1:11434"
    else
      ok "Ollama API responding"
      parsed="$(API_JSON="$api" MODEL="$MODEL" python3 - <<'PY'
import json, os, sys
try:
    d = json.loads(os.environ["API_JSON"])
except Exception as exc:  # noqa: BLE001
    print("absent unparseable /api/ps: %s" % exc)
    sys.exit(0)
name = os.environ["MODEL"]
models = d.get("models") or []
hit = next((m for m in models if m.get("name") == name or m.get("model") == name), None)
if hit is None:
    print("absent model not loaded: %s" % name)
else:
    print("ok size_vram=%s size=%s" % (hit.get("size_vram", 0), hit.get("size", 0)))
PY
)"
      verdict="${parsed%% *}"
      detail="${parsed#* }"
      if [ "$verdict" = "ok" ]; then
        ok "model loaded ($detail)"
        vram="$(printf '%s' "$detail" | sed -n 's/.*size_vram=\([0-9-]*\).*/\1/p')"
        if [ "${vram:-0}" -gt 0 ] 2>/dev/null; then
          ok "GPU-resident (size_vram=$vram bytes)"
        else
          bad "size_vram=0 — model is CPU-only (Vulkan did not engage)"
        fi
      else
        bad "$detail"
      fi
    fi

    if [ "$BENCH" = "1" ]; then
      breq="$(curl -fsS --max-time 900 http://127.0.0.1:11434/api/generate \
        -H 'Content-Type: application/json' \
        -d "{\"model\":\"$MODEL\",\"prompt\":\"Reply with one word.\",\"stream\":false,\"options\":{\"num_predict\":16}}" \
        2>/dev/null || true)"
      if [ -z "$breq" ]; then
        bad "bench generate failed (no response)"
      else
        bparsed="$(GEN_JSON="$breq" python3 - <<'PY'
import json, os, sys
try:
    d = json.loads(os.environ["GEN_JSON"])
except Exception:  # noqa: BLE001
    print("unparseable")
    sys.exit(0)
ec = d.get("eval_count", 0) or 0
ed = d.get("eval_duration", 0) or 0
rate = (ec / (ed / 1e9)) if ed else 0.0
print("eval_count=%s eval_rate=%.1f tok/s" % (ec, rate))
PY
)"
        ok "bench: $bparsed"
      fi
    fi
    ;;

  *)
    bad "no local-LLM backend found (llama-server on :8080, or ollama)"
    ;;
esac

if [ "$fail" -eq 0 ]; then
  echo "RESULT: PASS"
  exit 0
fi
echo "RESULT: FAIL (1 or more checks failed)"
exit 1
