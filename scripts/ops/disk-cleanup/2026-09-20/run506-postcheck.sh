#!/bin/bash
# t_69a82434 run 506 — post-reap verification (read-only).
set -u
H=/home/fleet
echo "=== run 506 post-reap verification ==="
date +%FT%T%z
echo
echo "=== df -B1 / ==="
df -B1 / | tail -1
df -h / | tail -1
echo
echo "=== deleted-target existence check (all must be 'gone') ==="
for p in "$H/.cache/uv" "$H/go/pkg/mod" "$H/.gocache-091905" "$H/.gocache-gate" \
         "$H/.gotmp-091905" "$H/.gotmp-gate"; do
  if [ -e "$p" ]; then echo "PRESENT $p"; else echo "gone    $p"; fi
done
echo
echo "=== held targets still present (expected PRESENT) ==="
for p in "$H/.cache/huggingface" "$H/.gocache-t9fbe" "$H/.gotmp-t9fbe" "$H/.local/share/opencode/opencode.db" "$H/.hermes/bot/burn_attribution.db"; do
  if [ -e "$p" ]; then printf 'PRESENT %s (%s bytes)\n' "$p" "$(du -sb "$p" 2>/dev/null | cut -f1)"; else echo "gone    $p"; fi
done
echo
echo "=== services / containers ==="
docker ps --format '{{.Names}}\t{{.Status}}'
systemctl --user is-active hermes-gateway.service
echo
echo "=== docker dangling volumes (must be empty) ==="
docker volume ls -f dangling=true -q
echo "=== docker system df ==="
docker system df
echo
echo "=== state.db corruption-copy census (must be 0) ==="
find "$H/.hermes/profiles" \( -name 'state.db.corrupted-*' -o -name 'state.db.corrupt-backup' -o -name 'state.db.malformed-backup-*' -o -name 'state.recovered-*.sql' \) 2>/dev/null | head
echo "count: $(find "$H/.hermes/profiles" \( -name 'state.db.corrupted-*' -o -name 'state.db.corrupt-backup' -o -name 'state.db.malformed-backup-*' -o -name 'state.recovered-*.sql' \) 2>/dev/null | wc -l)"
echo
echo "=== gate_tick_state entry for admin:t_69a82434 ==="
python3 - <<'PYEOF' 2>/dev/null || grep -o '"admin:t_69a82434"[^}]*}' "$H/.hermes/bot/gate_tick_state.json"
import json
p = "/home/fleet/.hermes/bot/gate_tick_state.json"
s = json.load(open(p))
print(json.dumps({k: v for k, v in s.items() if "t_69a82434" in k}, indent=1))
PYEOF
echo
echo "=== worker profile state.db writable ==="
ls -la "$H/.hermes/profiles/worker-admin/state.db" 2>/dev/null
echo "POSTCHECK-DONE"
