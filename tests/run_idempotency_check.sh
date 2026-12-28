#!/usr/bin/env bash
# tests/run_idempotency_check.sh
#
# Proves the 23-state-sync role is idempotent by running it twice against an
# ISOLATED sandbox (throwaway HOME + a minimal fixture repo seeded with sample
# sources). The second run must report changed=0, failed=0.
#
# Why a sandbox: the role copies repo->live and may install systemd units /
# crontab entries. Running it against the real host mutates real state. A
# fixture with a fake HOME exercises every code branch (engine, operator,
# state_sync.py, manager tree incl. nested memories/, worker-base, systemd
# units, daemon-reload guard, crontab parse) with ZERO side effects on the host.
#
# Usage:
#   bash tests/run_idempotency_check.sh          # run + cleanup
#   KEEP=1 bash tests/run_idempotency_check.sh    # keep fixture for inspection
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"   # worktree root
ROLE_SRC="$REPO_DIR/roles/23-state-sync"
SSTEST="$(mktemp -d -t sstest.XXXXXX)"
trap '[ -n "${KEEP:-}" ] || rm -rf "$SSTEST"' EXIT

FIX="$SSTEST/repo"
HOME_FAKE="$SSTEST/home"
export HOME="$HOME_FAKE"          # the role resolves destinations via $HOME

echo "== fixture: $FIX"
echo "== fake HOME: $HOME_FAKE"

# --- copy the role under test into the fixture repo -----------------------------
mkdir -p "$FIX/roles"
cp -r "$ROLE_SRC" "$FIX/roles/23-state-sync"

# --- seed sample sources (every branch must have an input) ---------------------
mkdir -p "$FIX/scripts/engine" "$FIX/scripts/operator" "$FIX/scripts/sync"
echo 'print("engine")'  > "$FIX/scripts/engine/hello.py"
echo '#!/usr/bin/env bash' > "$FIX/scripts/engine/run.sh"; chmod +x "$FIX/scripts/engine/run.sh"
echo 'print("op")'      > "$FIX/scripts/operator/op_tool.py"
echo 'print("sync")'    > "$FIX/scripts/sync/state_sync.py"

mkdir -p "$FIX/state/manager/cron" "$FIX/state/manager/memories"
echo "# manager SOUL"   > "$FIX/state/manager/SOUL.md"
echo "name: manager"    > "$FIX/state/manager/profile.yaml"
echo '[]'               > "$FIX/state/manager/cron/jobs.json"
echo "# mem"            > "$FIX/state/manager/memories/MEMORY.md"
echo "# nested ok"      > "$FIX/state/manager/memories/projects.md"

mkdir -p "$FIX/state/worker-base"
echo "# worker SOUL"    > "$FIX/state/worker-base/SOUL.md"
echo "name: worker-base" > "$FIX/state/worker-base/profile.yaml"

# crontab: single standard-format entry (5 schedule fields + job)
cat > "$FIX/state/crontab.txt" <<'EOF'
# managed by 23-state-sync
*/10 * * * * /usr/local/bin/gh_ngit_watchdog.py --daemon
EOF

mkdir -p "$FIX/systemd"
cat > "$FIX/systemd/sample-app.service" <<'EOF'
[Unit]
Description=Sample unit for state-sync idempotency test
[Service]
ExecStart=/bin/true
[Install]
WantedBy=default.target
EOF

# --- minimal playbook importing only 23-state-sync ----------------------------
cat > "$FIX/playbook.yml" <<'YAML'
---
- name: 23-state-sync idempotency test
  hosts: localhost
  connection: local
  gather_facts: no
  vars:
    hermes_home: "{{ lookup('env','HOME') }}/.hermes"
    bot_dir: "{{ lookup('env','HOME') }}/.hermes/bot"
    scripts_dir: "{{ lookup('env','HOME') }}/.hermes/scripts"
    repo_dir: "{{ playbook_dir }}"
    state_sync_manage_crontab: false   # don't mutate the real user crontab
  tasks:
    - import_role: { name: 23-state-sync }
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
ansible-playbook "$FIX/playbook.yml" --syntax-check

# capture the recap lines
OUT1="$(run_playbook 1 | tee /dev/stderr)"
OUT2="$(run_playbook 2 | tee /dev/stderr)"

echo
echo "########## ASSERTIONS ##########"
fail=0
extract () { printf '%s' "$1" | grep -oE "$2=[0-9]+" | grep -oE '[0-9]+' || echo 0; }

c1=$(extract "$OUT1" 'changed'); f1=$(extract "$OUT1" 'failed')
c2=$(extract "$OUT2" 'changed'); f2=$(extract "$OUT2" 'failed')
echo "run1: changed=$c1 failed=$f1   (expect failed=0; changed>0 on first apply)"
echo "run2: changed=$c2 failed=$f2   (expect changed=0 failed=0)"

[ "$f1" -eq 0 ] || { echo "FAIL: run1 had failures"; fail=1; }
[ "$f2" -eq 0 ] || { echo "FAIL: run2 had failures"; fail=1; }
[ "$c2" -eq 0 ] || { echo "FAIL: run2 was not idempotent (changed=$c2)"; fail=1; }

echo
echo "########## FILE-LANDING CHECKS ##########"
check () { # path  desc
  if [ -e "$1" ]; then echo "OK   $2 -> $1"; else echo "MISS $2 -> $1"; fail=1; fi
}
check "$HOME_FAKE/.hermes/bot/hello.py"            "engine -> bot"
check "$HOME_FAKE/.hermes/bot/run.sh"              "engine .sh -> bot"
check "$HOME_FAKE/.hermes/bot/state_sync.py"       "state_sync.py -> bot"
check "$HOME_FAKE/scripts/op_tool.py"             "operator -> ~/scripts"
check "$HOME_FAKE/.hermes/profiles/manager/SOUL.md"            "manager SOUL"
check "$HOME_FAKE/.hermes/profiles/manager/cron/jobs.json"     "manager cron"
check "$HOME_FAKE/.hermes/profiles/manager/memories/MEMORY.md" "nested memories"
check "$HOME_FAKE/.hermes/profiles/manager/memories/projects.md" "nested memories (deep)"
check "$HOME_FAKE/.hermes/profiles/worker-base/SOUL.md"        "worker-base SOUL"
check "$HOME_FAKE/.config/systemd/user/sample-app.service"     "systemd unit"

echo
if [ "$fail" -eq 0 ]; then
  echo "RESULT: PASS — idempotent (run2 changed=0) and all files landed."
  exit 0
else
  echo "RESULT: FAIL — see above."
  exit 1
fi
