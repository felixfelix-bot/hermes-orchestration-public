#!/usr/bin/env bash
# ============================================================================
# fleet_drill.sh — fault-injection drill for the fleet prevention layer (H.8).
#
# Runs entirely in a throwaway HOME so it never perturbs the live fleet.
# Verifies, in order:
#   1. admission cap holds under concurrent spawns
#   2. a freeze sentinel blocks all admission
#   3. the throttle cap file lowers admission
#   4. remediate quarantine writes all three sentinels
#   5. arbiter + remediate: synthetic storm -> freeze
#   6. LKG snapshot -> drift -> rollback restores
#
# Usage: fleet_drill.sh
# Exit 0 = all pass.
# ============================================================================
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WRAP="${HERMES_WRAPPER:-$HOME/.hermes/scripts/kanban-crash-wrapper.sh}"
T="$(mktemp -d /tmp/fleet-drill.XXXXXX)"
FAIL=0
pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; FAIL=$((FAIL+1)); }

mkdir -p "$T/.hermes/bot/peers" "$T/.hermes/scripts" "$T/.hermes/logs"
cp "$HERE/fleet_arbiter.py" "$HERE/fleet_remediate.py" "$HERE/fleet_lkg.py" "$T/.hermes/scripts/"
cat > "$T/.hermes/bot/fleet.json" <<'EOF'
{"node":"drill","role":"canary","caps":{"max_workers":2,"storm_ticks":2,"clean_ticks":2,"cooldown_s":0,"max_actions":10,"action_window_s":1800,"quarantine_cycles":99}}
EOF
printf 'model:\n  default: drill\n' > "$T/.hermes/config.yaml"

# 1. admission cap = 2, launch 8 -> expect 2 admitted
rm -rf "$T/.hermes/bot/.fleet_slots"
res="$T/cap.txt"; : > "$res"
drill_spawn() {
  HOME="$T" HERMES_REAL_BIN=/bin/sleep HERMES_KANBAN_TASK="t_$1" HERMES_FLEET_CAP=2 \
    bash "$WRAP" 4 >/dev/null 2>&1; echo $?
}
export -f drill_spawn 2>/dev/null || true
for i in $(seq 1 8); do (HOME="$T" HERMES_REAL_BIN=/bin/sleep HERMES_KANBAN_TASK="t_$i" HERMES_FLEET_CAP=2 bash "$WRAP" 4 >/dev/null 2>&1; echo $? >> "$res") & done
wait
admitted=$(grep -c '^0$' "$res"); gated=$(grep -c '^75$' "$res")
if [[ "$admitted" -eq 2 && "$gated" -eq 6 ]]; then pass "cap holds (2 admitted / 6 gated)"; else fail "cap: admitted=$admitted gated=$gated"; fi
pkill -f '/bin/sleep 4' 2>/dev/null || true

# 2. freeze blocks admission
: > "$T/.hermes/bot/.dispatch_frozen"
HOME="$T" HERMES_REAL_BIN=/bin/sleep HERMES_KANBAN_TASK=t_fr HERMES_FLEET_CAP=2 bash "$WRAP" 2 >/dev/null 2>&1
[[ $? -eq 75 ]] && pass "freeze blocks spawn" || fail "freeze did not block"
rm -f "$T/.hermes/bot/.dispatch_frozen"

# 3. throttle cap file lowers cap to 1
printf '{"cap":1,"reason":"drill"}' > "$T/.hermes/bot/.fleet_cap"
rm -rf "$T/.hermes/bot/.fleet_slots"; res2="$T/cap2.txt"; : > "$res2"
for i in $(seq 1 5); do (HOME="$T" HERMES_REAL_BIN=/bin/sleep HERMES_KANBAN_TASK="x_$i" HERMES_FLEET_CAP=4 bash "$WRAP" 3 >/dev/null 2>&1; echo $? >> "$res2") & done
wait
a2=$(grep -c '^0$' "$res2")
[[ "$a2" -eq 1 ]] && pass "throttle cap -> 1 admitted" || fail "throttle: admitted=$a2"
rm -f "$T/.hermes/bot/.fleet_cap"; pkill -f '/bin/sleep 3' 2>/dev/null || true

# 4. quarantine writes all three sentinels
HERMES_HOME="$T/.hermes" python3 "$T/.hermes/scripts/fleet_remediate.py" quarantine --reason drill >/dev/null 2>&1
if [[ -e "$T/.hermes/ESTOP" && -e "$T/.hermes/bot/.dispatch_frozen" && -e "$T/.hermes/bot/.fleet_quarantine" ]]; then
  pass "quarantine writes ESTOP + frozen + quarantine"
else fail "quarantine sentinels missing"; fi
rm -f "$T/.hermes/ESTOP" "$T/.hermes/bot/.dispatch_frozen" "$T/.hermes/bot/.fleet_quarantine"

# 5. arbiter + remediate: synthetic storm -> freeze
NOW=$(date +%s)
cat > "$T/.hermes/bot/fleet_health.json" <<EOF
{"node":"drill","role":"canary","ts":$NOW,"load1_per_cpu":13.0,"mem_available_mb":700,"hermes_workers":3,"waste_ratio":1.0}
EOF
HERMES_HOME="$T/.hermes" python3 "$T/.hermes/scripts/fleet_arbiter.py" --apply >/dev/null 2>&1
HERMES_HOME="$T/.hermes" python3 "$T/.hermes/scripts/fleet_arbiter.py" --apply >/dev/null 2>&1
if [[ -e "$T/.hermes/ESTOP" && -e "$T/.hermes/bot/.dispatch_frozen" ]]; then
  pass "arbiter+remediate storm -> freeze"
else fail "arbiter did not freeze on storm"; fi
rm -f "$T/.hermes/ESTOP" "$T/.hermes/bot/.dispatch_frozen"

# 6. LKG snapshot -> drift -> rollback
export HERMES_HOME="$T/.hermes"
python3 "$T/.hermes/scripts/fleet_lkg.py" snapshot --label drill >/dev/null 2>&1
SID=$(python3 -c "import json;print(json.load(open('$T/.hermes/bot/fleet_lkg/index.json'))['snapshots'][0]['id'])")
python3 "$T/.hermes/scripts/fleet_lkg.py" mark-good "$SID" >/dev/null 2>&1
printf 'model:\n  default: DRIFTED\n' > "$T/.hermes/config.yaml"
python3 "$T/.hermes/scripts/fleet_lkg.py" restore "$SID" --yes >/dev/null 2>&1
if grep -q 'default: drill' "$T/.hermes/config.yaml"; then pass "LKG rollback restored config"; else fail "LKG rollback failed"; fi

rm -rf "$T"
echo "-----"
if [[ "$FAIL" -eq 0 ]]; then echo "DRILL: ALL PASS"; else echo "DRILL: $FAIL FAILURE(S)"; fi
exit "$FAIL"
