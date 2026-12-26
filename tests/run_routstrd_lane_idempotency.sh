#!/usr/bin/env bash
# tests/run_routstrd_lane_idempotency.sh
#
# Proves roles/51-routstrd-lane is idempotent (run 2 = changed=0 failed=0),
# renders the systemd unit for real, and that systemd-analyze accepts it.
#
# Why a sandbox: the role copies repo->live, installs a systemd user unit and
# (by default) a crontab entry. Against the real host that mutates production —
# the lane is being converted from a hand-started stray DURING this deploy, so
# there is only one user manager and one crontab. The fixture therefore runs
# under a throwaway HOME with `routstrd_lane_manage_service=false` and
# `routstrd_lane_manage_crontab=false` (the same escape hatch role 23 uses with
# `state_sync_manage_crontab`), which exercises every file-landing branch with
# ZERO side effects on the host.
#
# Usage:  bash tests/run_routstrd_lane_idempotency.sh
#         KEEP=1 bash tests/run_routstrd_lane_idempotency.sh   # keep fixture
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROLE_SRC="$REPO_DIR/roles/51-routstrd-lane"
SSTEST="$(mktemp -d -t routstrdlane.XXXXXX)"
trap '[ -n "${KEEP:-}" ] || rm -rf "$SSTEST"' EXIT

FIX="$SSTEST/repo"
export HOME="$SSTEST/home"
mkdir -p "$HOME"

echo "== fixture: $FIX"
echo "== fake HOME: $HOME"

# --- fixture repo: the role + the guard it ships -----------------------------
mkdir -p "$FIX/roles" "$FIX/scripts/fleet"
cp -r "$ROLE_SRC" "$FIX/roles/51-routstrd-lane"
cp "$REPO_DIR/scripts/fleet/routstrd_lane_guard.sh" "$FIX/scripts/fleet/routstrd_lane_guard.sh"

# --- fake toolchain: prefer the REAL mount so the mount pin resolves for real -
REAL_BUN_MOUNT=/mnt/node-b-lexar
REAL_BUN_TREE="$REAL_BUN_MOUNT/cw-offload/bun"
if [ -d "$REAL_BUN_TREE/install/global/node_modules/routstrd/dist/daemon" ]; then
  ln -s "$REAL_BUN_TREE" "$HOME/.bun"
  echo "== ~/.bun -> $REAL_BUN_TREE (real mount: mount pin is resolved for real)"
  MOUNT_EXPECTED="$REAL_BUN_MOUNT"
else
  mkdir -p "$HOME/.bun/bin" "$HOME/.bun/install/global/node_modules/routstrd/dist/daemon"
  printf '#!/bin/sh\nexit 0\n' > "$HOME/.bun/bin/bun"; chmod +x "$HOME/.bun/bin/bun"
  : > "$HOME/.bun/install/global/node_modules/routstrd/dist/index.js"
  : > "$HOME/.bun/install/global/node_modules/routstrd/dist/daemon/index.js"
  ln -s ../install/global/node_modules/routstrd/dist/index.js "$HOME/.bun/bin/routstrd"
  echo "== ~/.bun is a synthetic tree (real mount absent); mount pin falls back"
  MOUNT_EXPECTED=""
fi

# --- the wallet + config the role gates on -----------------------------------
mkdir -p "$HOME/.routstrd/wallet" "$HOME/.hermes/scripts" "$HOME/.config/systemd/user"
printf '{"port":8008,"host":"127.0.0.1"}\n' > "$HOME/.routstrd/config.json"

# --- the funding guard lives in ANOTHER repo: only reference it here ---------
MRE="$HOME/merchant-routing-engine"
mkdir -p "$MRE/scripts" "$MRE/logs"
printf '#!/usr/bin/env python3\nprint("funding guard stub")\n' > "$MRE/scripts/routstrd_funding_guard.py"
chmod +x "$MRE/scripts/routstrd_funding_guard.py"

# --- minimal playbook importing only this role -------------------------------
cat > "$FIX/playbook.yml" <<'YAML'
---
- name: 51-routstrd-lane idempotency test
  hosts: localhost
  connection: local
  gather_facts: no
  vars:
    repo_dir: "{{ playbook_dir }}"
    hermes_home: "{{ lookup('env','HOME') }}/.hermes"
    routstrd_lane_home: "{{ lookup('env','HOME') }}"
    # never touch the real user systemd manager or the real crontab
    routstrd_lane_manage_service: false
    routstrd_lane_manage_crontab: false
    routstrd_funding_guard_script: "{{ lookup('env','HOME') }}/merchant-routing-engine/scripts/routstrd_funding_guard.py"
    routstrd_funding_guard_log: "{{ lookup('env','HOME') }}/merchant-routing-engine/logs/routstrd_funding_guard.log"
  tasks:
    - import_role: { name: 51-routstrd-lane }
YAML

run_playbook () {
  local label="$1"; shift
  echo
  echo "===== RUN $label ====="
  set +e
  ansible-playbook "$FIX/playbook.yml" -i localhost, "$@" 2>&1
  set -e
}

echo
echo "########## SYNTAX CHECK ##########"
ansible-playbook "$FIX/playbook.yml" -i localhost, --syntax-check

OUT1="$(run_playbook 1 | tee /dev/stderr)"
OUT2="$(run_playbook 2 | tee /dev/stderr)"

echo
echo "########## ASSERTIONS ##########"
fail=0
extract () { printf '%s' "$1" | grep -oE "$2=[0-9]+" | grep -oE '[0-9]+' | tail -n1 || echo 0; }

c1=$(extract "$OUT1" 'changed'); f1=$(extract "$OUT1" 'failed')
c2=$(extract "$OUT2" 'changed'); f2=$(extract "$OUT2" 'failed')
echo "run1: changed=$c1 failed=$f1   (expect failed=0, changed>0 on first apply)"
echo "run2: changed=$c2 failed=$f2   (expect changed=0 failed=0)"

[ "$f1" -eq 0 ] || { echo "FAIL: run1 had failures"; fail=1; }
[ "$c1" -gt 0 ] || { echo "FAIL: run1 changed nothing (role did not land)"; fail=1; }
[ "$f2" -eq 0 ] || { echo "FAIL: run2 had failures"; fail=1; }
[ "$c2" -eq 0 ] || { echo "FAIL: run2 was not idempotent (changed=$c2)"; fail=1; }

echo
echo "########## FILE-LANDING CHECKS ##########"
check () { # path desc
  if [ -e "$1" ]; then echo "OK   $2 -> ${1/#$HOME/\$HOME}"; else echo "MISS $2 -> $1"; fail=1; fi
}
check "$HOME/.config/systemd/user/routstrd.service"      "rendered unit"
check "$HOME/.hermes/scripts/routstrd_lane_guard.sh"     "single-instance guard"
check "$HOME/.routstrd/wallet"                           "pinned wallet dir"

UNIT="$HOME/.config/systemd/user/routstrd.service"
GREP_OPTS=(-G)

echo
echo "########## RENDERED UNIT ##########"
cat "$UNIT"

unit_has () { # pattern desc
  if grep -qE "$1" "$UNIT"; then echo "OK   $2"; else echo "MISS $2 (/$1/)"; fail=1; fi
}
unit_has '^RequiresMountsFor=.+'                                  "mount ordering pinned"
unit_has '^Environment=ROUTSTRD_WALLET_DIR=%h/\.routstrd/wallet$' "wallet pinned to the NEW path"
unit_has '^Environment=ROUTSTRD_DIR=%h/\.routstrd$'               "config dir pinned"
unit_has '^Restart=always$'                                       "Restart=always"
unit_has '^StartLimitBurst=[0-9]+$'                               "restart is bounded"
unit_has '^ExecStartPre=.*routstrd_lane_guard\.sh --port 8008$'   "second-instance guard wired"
unit_has '^WantedBy=default\.target$'                             "boot-enabled (default.target)"

if [ -n "$MOUNT_EXPECTED" ]; then
  if grep -q "^RequiresMountsFor=.*$MOUNT_EXPECTED" "$UNIT"; then
    echo "OK   mount pin resolved to the real mount ($MOUNT_EXPECTED)"
  else
    echo "FAIL mount pin did not resolve to $MOUNT_EXPECTED"
    echo "     $(grep '^RequiresMountsFor=' "$UNIT")"
    fail=1
  fi
fi
if grep -v '^[[:space:]]*#' "$UNIT" | grep -q '\.cocod'; then
  echo "FAIL legacy ~/.cocod path leaked into the unit (non-comment line)"; fail=1
else
  echo "OK   no legacy ~/.cocod path in the unit's settings"
fi

echo
echo "########## systemd-analyze verify ##########"
if command -v systemd-analyze >/dev/null 2>&1; then
  set +e
  systemd-analyze --user verify "$UNIT" 2>&1 | sed 's/^/  /'
  rc=${PIPESTATUS[0]}
  set -e
  echo "systemd-analyze --user verify rc=$rc"
  [ "$rc" -eq 0 ] || { echo "FAIL: systemd-analyze rejected the rendered unit"; fail=1; }
else
  echo "SKIP: systemd-analyze not available"
fi

echo
if [ "$fail" -eq 0 ]; then
  echo "RESULT: PASS — unit renders and verifies, run2 changed=0, all files landed."
  exit 0
else
  echo "RESULT: FAIL — see above."
  exit 1
fi
