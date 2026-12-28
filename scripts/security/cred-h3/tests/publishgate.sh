#!/usr/bin/env bash
# publishgate.sh — hermetic proof that the DEPLOYED ngit-verify-and-publish.sh
# refuses to publish a repo whose tip tree still carries a retired credential
# literal (the CRED-H1 "successor-npub re-leak" path).
#
# Why a separate harness: that script publishes with `git push --force --no-verify`,
# which bypasses every git hook, so the guard has to live in the script itself and
# be proven there.  This harness runs the REAL deployed script (not a copy) with
# nak/ngit/curl stubbed in a fake PATH so the flow reaches the pre-push gate
# without a relay session or a network push.
#
# Prints NO literal values.
set -uo pipefail

PUB="/home/fleet/hermes-orchestration/scripts/operator/ngit-verify-and-publish.sh"
# t_65604182 (review finding 10): hooks dir as a knob, so a revision can be
# proven before it is deployed (GIT_HOOKS_DIR=<staged set>).
HOOKS="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
GATE="$HOOKS/cred_gate.sh"
TBL="$HOOKS/cred-needles.txt"
WS="${CRED_PUBLISHGATE_WS:-$(mktemp -d "${TMPDIR:-/tmp}/cred-publishgate.XXXXXX")}"
PASS=0; FAIL=0
ok()  { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }

[ -n "${CRED_PUBLISHGATE_WS:-}" ] && rm -rf "$WS"
mkdir -p "$WS/bin"
cd "$WS" || exit 2   # never leave the shell in a directory this script deletes

# --- fake toolchain: succeeds at the state-event step, fails all network I/O ---
cat > "$WS/bin/nak" <<'EOF'
#!/usr/bin/env bash
# verify_state_event(): the script filters the relay's answer for the repo id it
# wants, so the stub simply returns an event whose pubkey matches the script's
# own placeholder and whose 'd' tag is the fixture repo id.
printf '{"pubkey":"RETRIEVE_FROM_VAULT","tags":[["d","cred-gate-fixture"]]}\n'
EOF
printf '#!/usr/bin/env bash\nexit 0\n' > "$WS/bin/ngit"
printf '#!/usr/bin/env bash\nexit 1\n' > "$WS/bin/curl"
# git's remote-helper for nostr:// — stubbed so the harness can never reach a relay
printf '#!/usr/bin/env bash\nexit 1\n' > "$WS/bin/git-remote-nostr"
chmod +x "$WS/bin/nak" "$WS/bin/ngit" "$WS/bin/curl" "$WS/bin/git-remote-nostr"

# --- fixtures: one repo whose committed master carries a retired literal, one clean
python3 - "$TBL" "$WS" <<'PY'
import os, subprocess, sys
tbl, ws = sys.argv[1], sys.argv[2]
needle = None
for line in open(tbl):
    if line.startswith('#') or not line.strip():
        continue
    rid, lit = line.rstrip('\n').split('\t', 1)
    if rid == 'masterpwd':
        needle = lit
if needle is None:
    sys.exit('fixture: masterpwd rule not found in needle table')
for name, body in (('dirty', f'LOGIN_PASSWORD={needle}\n'), ('clean', 'ordinary prose\n')):
    d = os.path.join(ws, name)
    os.makedirs(d, exist_ok=True)
    subprocess.run(['git', 'init', '-q', '-b', 'master', d], check=True)
    # repo-local hooksPath -> the CRED-H3 fleet hooks must not interfere with fixture setup
    subprocess.run(['git', 'config', '--local', 'core.hooksPath', os.path.join(d, '.no-hooks')], cwd=d, check=True)
    subprocess.run(['git', '-c', 'user.name=pubgate', '-c', 'user.email=pubgate@localhost',
                    'add', '-A'], cwd=d, check=True)
    open(os.path.join(d, 'payload.txt'), 'w').write(body)
    subprocess.run(['git', '-c', 'user.name=pubgate', '-c', 'user.email=pubgate@localhost',
                    'add', 'payload.txt'], cwd=d, check=True)
    subprocess.run(['git', '-c', 'user.name=pubgate', '-c', 'user.email=pubgate@localhost',
                    'commit', '-q', '--no-verify', '-m', 'fixture'], cwd=d, check=True)
print('fixtures ready (dirty master carries masterpwd, clean master does not)')
PY

echo "== 0: structural — both push sites are guarded =="
bash -n "$PUB" && ok "deployed script parses (bash -n)" || bad "deployed script has a syntax error"
n_call=$(grep -c 'require_clean_credentials' "$PUB")
[ "$n_call" = 3 ] && ok "guard defined once + called at both push sites (3 refs)" \
                 || bad "expected 3 references to the guard, found $n_call"
push_lines=$(grep -n 'git push --force --no-verify' "$PUB" | cut -d: -f1 | tr '\n' ' ')
guard_lines=$(grep -n 'require_clean_credentials "\$REPO_PATH"\|require_clean_credentials "\$FRESH_DIR"' "$PUB" | cut -d: -f1 | tr '\n' ' ')
echo "      push sites: ${push_lines}   guard call sites: ${guard_lines}"
python3 - "$PUB" <<'PY' && ok "every push site is preceded by its own guard call" || bad "a push site is unguarded"
import re, sys
lines = open(sys.argv[1]).read().splitlines()
# comments in the header mention the push command; only real commands count
code = [l for l in lines if not l.lstrip().startswith('#')]
pushes = [i for i, l in enumerate(code) if 'git push --force --no-verify' in l]
guards = [i for i, l in enumerate(code) if re.search(r'require_clean_credentials "(?:\$REPO_PATH|\$FRESH_DIR)"', l)]
for p in pushes:
    assert any(g < p for g in guards), f'push at code line {p+1} has no earlier guard call'
assert len(pushes) == len(guards) == 2, f'expected 2 push + 2 guard sites, got {len(pushes)}/{len(guards)}'
PY

echo "== 1: DIRTY master — the publish must be REFUSED before any push =="
PATH="$WS/bin:$PATH" "$PUB" cred-gate-fixture "$WS/dirty" "cred-gate proof" >"$WS/dirty.out" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "script exited non-zero (rc=$RC)" || bad "script exited 0 on a dirty tree"
grep -q 'REFUSING TO PUBLISH' "$WS/dirty.out" && ok "output says REFUSING TO PUBLISH" || bad "no refusal message"
grep -q 'not credential-clean' "$WS/dirty.out" && ok "refusal names the repo/ref" || bad "refusal lacks the reason"
grep -q 'CRED-GATE' "$WS/dirty.out" && ok "refusal carries the CRED-GATE finding" || bad "no CRED-GATE finding line"
grep -q 'Git data still missing' "$WS/dirty.out" && bad "execution continued past the gate to the push" \
                                                || ok "execution stopped at the gate (no push phase reached)"
grep -q 'REFUSING TO PUBLISH' "$WS/dirty.out" && ok "  (human-fixable hint present:)" || true
grep -q 'RETRIEVE_FROM_VAULT' "$WS/dirty.out" && ok "  hint tells the operator the replacement value" || true

echo "== 2: CLEAN master — the publish is allowed through the gate =="
PATH="$WS/bin:$PATH" "$PUB" cred-gate-fixture "$WS/clean" "cred-gate proof" >"$WS/clean.out" 2>&1
RC=$?
grep -q 'credential gate: master is clean' "$WS/clean.out" && ok "clean tree passes the gate" || bad "clean tree was refused"
grep -q 'REFUSING TO PUBLISH' "$WS/clean.out" && bad "clean tree wrongly refused" || ok "no false refusal on a clean tree"

echo "== 3: gate unavailable — fail closed (never publish unguarded) =="
CRED_GATE="/nonexistent/cred_gate.sh" PATH="$WS/bin:$PATH" "$PUB" cred-gate-fixture "$WS/clean" "x" >"$WS/nogate.out" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "missing gate => publish refused (rc=$RC)" || bad "published with no gate installed"
grep -qi 'credential gate missing' "$WS/nogate.out" && ok "output names the missing gate" || bad "unclear failure mode"

echo "== 4: leaked-literal check on this harness's own output =="
if grep -qF -f <(grep -v '^#' "$TBL" | cut -f2) "$WS/dirty.out" "$WS/clean.out" "$WS/nogate.out" 2>/dev/null; then
    bad "a literal value appeared in the harness output"
else
    ok "no literal value in any harness output"
fi

echo ""
echo "== summary: $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
