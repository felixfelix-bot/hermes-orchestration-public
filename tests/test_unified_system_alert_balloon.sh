#!/usr/bin/env bash
# Regression test for check_balloon_board() in unified-system-alert.sh.
#
# Bug (2026-09-13): the kanbanstr board-sync cron job (output dir
# 701ca7a1bd3e) prints one summary line per board, e.g.
#     Board: balloon  (kanbanstr id: balloon-board)
#     ✅ Board event published (balloon-board)
# The loose `balloon.*board` matcher treated that as a balloon *hardware*
# signal, so the BALLOON-BOARD|medium alert fired every sync cycle while no
# board was even connected. Real hardware signals (BOOTSEL / RP2040 /
# board_watcher / board detect) must still raise it.
#
# Hermetic: drives check_balloon_board() through USA_CRON_OUTPUT_DIR.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Locate the alert script across layouts: the live install keeps it next to the
# test (profiles/manager/scripts/); the repo keeps the versioned copy under
# state/manager/scripts/. USA_SCRIPT overrides for hermetic runs.
if [ -n "${USA_SCRIPT:-}" ]; then
  SCRIPT="$USA_SCRIPT"
elif [ -f "$HERE/../unified-system-alert.sh" ]; then
  SCRIPT="$HERE/../unified-system-alert.sh"
elif [ -f "$HERE/../state/manager/scripts/unified-system-alert.sh" ]; then
  SCRIPT="$HERE/../state/manager/scripts/unified-system-alert.sh"
else
  SCRIPT="$HERE/../unified-system-alert.sh"
fi

if [ ! -f "$SCRIPT" ]; then
  echo "FATAL: $SCRIPT not found"
  exit 2
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

mkdir -p "$TMP/kanbanstr/701ca7a1bd3e" "$TMP/hardware/aaaaaaaaaaaa"
mkdir -p "$TMP/mixed/701ca7a1bd3e" "$TMP/mixed/cccccccccccc"
mkdir -p "$TMP/quiet/701ca7a1bd3e"
mkdir -p "$TMP/digest/eeeeeeeeeeee"

# --- fixture: kanban board digest quoting a task TITLE that mentions RP2040 ---
# (live false positive 2026-09-13 15:xx: a task title "HARM-T8: HW session 2 —
#  RP2040 pairs @868 + @2440" inside a board digest raised BALLOON-BOARD)
cat > "$TMP/digest/eeeeeeeeeeee/now.md" <<'EOF'
# Cron Job: kanban-board-digest

## Ready
- **[e80-bench]** `t_8ebe572a` HARM-T8: HW session 2 — RP2040 pairs @868 + @2440 _(worker-balloon)_
- **[firmware]** `t_1a2b3c4d` BOOTSEL controller bring-up _(worker-admin)_
EOF

# --- fixture: kanbanstr board-sync chatter (the false positive) ---------------
cat > "$TMP/kanbanstr/701ca7a1bd3e/now.md" <<'EOF'
# Cron Job: kanbanstr-board-sync

Syncing 100 non-empty board(s): admin, auditable-voting, balloon, e80-bench, fips

Board: balloon  (kanbanstr id: balloon-board)
  ✅ Board event published (balloon-board)

Board: esp32-balloon-integration  (kanbanstr id: esp32-balloon-integration-board)
  ✅ Board event published (esp32-balloon-integration-board)
EOF
cp "$TMP/kanbanstr/701ca7a1bd3e/now.md" "$TMP/mixed/701ca7a1bd3e/now.md"

# --- fixture: a genuine hardware signal --------------------------------------
printf 'board_watcher: BOOTSEL hold detected on RP2040, board re-enumerated\n' \
  > "$TMP/hardware/aaaaaaaaaaaa/now.md"
printf 'board_watcher: BOOTSEL hold detected on RP2040, board re-enumerated\n' \
  > "$TMP/mixed/cccccccccccc/now.md"

# --- fixture: nothing at all --------------------------------------------------
printf 'nothing to see here\n' > "$TMP/quiet/701ca7a1bd3e/now.md"

count_balloon_alerts() {
  local fixture="$1"
  (
    set +u
    export USA_CRON_OUTPUT_DIR="$fixture"
    # shellcheck disable=SC1090
    source "$SCRIPT" >/dev/null 2>&1
    ALERTS=()
    check_balloon_board >/dev/null 2>&1
    local n=0 a
    for a in ${ALERTS[@]+"${ALERTS[@]}"}; do
      case "$a" in BALLOON-BOARD\|*) n=$((n + 1)) ;; esac
    done
    printf '%s' "$n"
  )
}

PASS=0
FAIL=0
check() { # label expected actual
  if [ "$2" = "$3" ]; then
    echo "PASS: $1 (alerts=$3)"
    PASS=$((PASS + 1))
  else
    echo "FAIL: $1 — expected $2 alerts, got $3"
    FAIL=$((FAIL + 1))
  fi
}

check "kanbanstr board-sync chatter is NOT hardware" 0 "$(count_balloon_alerts "$TMP/kanbanstr")"
check "real BOOTSEL/RP2040 signal IS hardware" 1 "$(count_balloon_alerts "$TMP/hardware")"
check "mixed: exactly one alert (hardware only)" 1 "$(count_balloon_alerts "$TMP/mixed")"
check "unrelated cron output raises nothing" 0 "$(count_balloon_alerts "$TMP/quiet")"
check "kanban digest quoting a task title is NOT hardware" 0 "$(count_balloon_alerts "$TMP/digest")"

echo "---"
echo "$PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
