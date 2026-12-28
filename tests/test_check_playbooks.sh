#!/usr/bin/env bash
# test_check_playbooks.sh — hermetic regression test for the D-143 pre-merge
# playbook check gate (scripts/ci/check_playbooks.sh).
#
# Runs the gate against a THROWAWAY repo with a fake `ansible-playbook` (no
# network, no fleet host touched) and asserts the honest-rc contract:
#   * a failing playbook  -> exit 1 + `playbook_check: fail`
#   * a passing playbook  -> exit 0 + `playbook_check: pass`
#   * `--cron` on success -> ZERO bytes on stdout (anomaly-only watchdog)
#   * a budget of 0       -> fail closed, never a vacuous green
#
# Usage: tests/test_check_playbooks.sh
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATE="$REPO_ROOT/scripts/ci/check_playbooks.sh"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

fails=0
check() { # check <name> <expected-rc> <actual-rc>
  if [ "$2" = "$3" ]; then echo "PASS $1"; else echo "FAIL $1 (want rc=$2 got rc=$3)"; fails=$((fails+1)); fi
}
contains() { # contains <name> <needle> <haystack>
  case "$3" in *"$2"*) echo "PASS $1";; *) echo "FAIL $1 (missing '$2')"; fails=$((fails+1));; esac
}

# --- fake ansible-playbook: fails iff the playbook name says "broken" --------
mkdir -p "$TMP/bin"
cat > "$TMP/bin/ansible-playbook" <<'EOF'
#!/usr/bin/env bash
for a in "$@"; do
  case "$a" in
    *broken*) echo "fatal: [node-a]: FAILED! => {\"msg\": \"simulated module failure\"}"; exit 1 ;;
  esac
done
echo "node-a : ok=1 changed=0 unreachable=0 failed=0"
exit 0
EOF
chmod 755 "$TMP/bin/ansible-playbook"

# --- throwaway repo ----------------------------------------------------------
mkdir -p "$TMP/repo/roles/99-demo/tasks"
touch "$TMP/repo/inventory.ini"
printf -- '---\n- hosts: all\n  roles: [99-demo]\n' > "$TMP/repo/playbook-good.yml"
printf -- '---\n- hosts: all\n' > "$TMP/repo/playbook-broken.yml"
printf -- '---\n- name: demo\n  debug: {msg: hi}\n' > "$TMP/repo/roles/99-demo/tasks/main.yml"
printf -- '---\n- hosts: all\n  roles: [99-demo]\n' > "$TMP/repo/playbook-governance.yml"

run() { ANSIBLE_PLAYBOOK_BIN="$TMP/bin/ansible-playbook" "$GATE" --repo "$TMP/repo" "$@"; }

# 1. broken playbook -> RED
out="$(run --playbooks playbook-broken.yml 2>&1)"; check "broken_playbook_red" 1 $?
contains "broken_playbook_evidence" "playbook_check: fail" "$out"

# 2. good playbook -> GREEN
out="$(run --playbooks playbook-good.yml 2>&1)"; check "good_playbook_green" 0 $?
contains "good_playbook_evidence" "playbook_check: pass" "$out"

# 3. --cron on success -> pure silence
out="$(run --cron --playbooks playbook-good.yml 2>&1)"; check "cron_green_rc" 0 $?
check "cron_green_silent_bytes" 0 "${#out}"

# 4. --cron on failure -> reports (never silent about a broken playbook)
out="$(run --cron --playbooks playbook-broken.yml 2>&1)"; check "cron_red_rc" 1 $?
contains "cron_red_reports" "playbook_check: fail" "$out"

# 5. zero budget -> fail closed (never a vacuous green)
out="$(run --max-seconds 0 --playbooks playbook-good.yml 2>&1)"; check "zero_budget_fails_closed" 1 $?

# 6. scoped role path builds a mini-playbook and runs it
out="$(run --roles 99-demo 2>&1)"; check "scoped_roles_green" 0 $?
contains "scoped_roles_generated" "scoped --check" "$out"

# 7. an unknown role is a hard error, not a silent pass
out="$(run --roles 99-nope 2>&1)"; check "unknown_role_errors" 2 $?

echo
if [ "$fails" -eq 0 ]; then echo "ALL PASS (test_check_playbooks.sh)"; exit 0; fi
echo "$fails check(s) FAILED"; exit 1
