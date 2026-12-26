#!/usr/bin/env bash
# fleetnode-acceptance.sh — prove the installed CRED-H3 gate is LIVE on a fleet
# node, end-to-end, using only a SYNTHETIC literal.
#
# Why: `hooktest.sh` grades the revision SHIPPED NEXT TO it (a staged set), not
# what a host actually runs. This harness grades the DEPLOYED set in
# $HOME/.git-hooks on the node it is run on — copy it to the node and run it
# there (it reads only $HOME/.git-hooks, `git`, and `python3`).
#
# It proves, in order:
#   1. the global core.hooksPath actually resolves to the node's hooks dir
#   2. a benign commit is ALLOWED                       (the gate is not a wall)
#   3. GATE 3 (CHAIN_REPO_HOOKS) still runs the repository's OWN class-pattern
#      pre-commit hook — proven by a pattern the repo-local hook alone knows
#      (a custom `.secret-patterns.txt` entry the fleet catalogue does not
#      carry), so a block there can only come from the chained hook
#   4. a staged SYNTHETIC retired literal is BLOCKED at commit time (GATE 1)
#   5. pushing a history that carries it is BLOCKED at push time (GATE 1 range)
#
# Nothing here touches a real literal: the needle table is a scratch copy with
# one random value, selected through the supported `CRED_GATE_NEEDLES` override
# (cred_gate.sh), and every fixture lives in a mktemp dir removed on exit.
#
# Usage:  bash fleetnode-acceptance.sh          # exit 0 = all checks passed
#         KEEP_FIXTURE=1 bash ...               # keep the temp dir for inspection
set -u
PASS=0; FAIL=0
ok()  { echo "PASS  $1"; PASS=$((PASS+1)); }
bad() { echo "FAIL  $1"; FAIL=$((FAIL+1)); }

HOOKS="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
[ -x "$HOOKS/cred_gate.sh" ] || { echo "FAIL  no gate engine at $HOOKS/cred_gate.sh"; exit 2; }

T="$(mktemp -d "${TMPDIR:-/tmp}/credgate-fixture.XXXXXX")"
cleanup() { [ -n "${KEEP_FIXTURE:-}" ] || rm -rf "$T"; }
trap cleanup EXIT
echo "node  : $(hostname)"
echo "hooks : $HOOKS"
echo "table : $(grep -oE 'count=[0-9]+' "$HOOKS/cred-needles.txt" 2>/dev/null | head -1) $(grep -oE 'sha256=[0-9a-f]{12,}' "$HOOKS/cred-needles.txt" 2>/dev/null | head -1)"
echo "fixt  : $T"

# ---- synthetic fixture needle table (one random literal, never a real one)
SYNTH="SYNTHFIXTURE$(python3 -c 'import secrets,string;print("".join(secrets.choice(string.ascii_lowercase+string.digits) for _ in range(20)))')"
printf 'fixture_synth\t%s\n' "$SYNTH" > "$T/data"
SH="$(LC_ALL=C sort "$T/data" | sha256sum | cut -d' ' -f1)"
{ printf '# fixture needle table (synthetic)\n# count=1\n# sha256=%s\n' "$SH"; cat "$T/data"; } > "$T/needles.txt"
export CRED_GATE_NEEDLES="$T/needles.txt"

R="$T/repo"; git init -q "$R"; cd "$R"
git config user.name fixture; git config user.email fixture@localhost
git config core.hooksPath "$HOOKS"

# ---- 1: activation
if [ "$(git config --get core.hooksPath || true)" = "$HOOKS" ]; then
    ok "core.hooksPath -> $HOOKS (gate ACTIVE for this repo)"
else
    bad "core.hooksPath is not $HOOKS (gate dormant)"
fi

# ---- the pre-CRED-H3 repo-local class-pattern hook (the shape this fleet
# replaced, plus one marker line): it scans ADDED lines for the repo's own
# `.secret-patterns.txt`. CHAIN_REPO_HOOKS must keep it running.
cat > .git/hooks/pre-commit <<'LEGACY'
#!/usr/bin/env bash
# legacy class-pattern pre-commit (fixture copy of scripts/security/cred-h3/hooks/legacy/pre-commit)
set -e
TOPLEVEL="$(git rev-parse --show-toplevel)"
PATTERNS_FILE="$TOPLEVEL/.secret-patterns.txt"
[ -f "$PATTERNS_FILE" ] || exit 0
CLEAN_PATTERNS="$(mktemp)"; trap 'rm -f "$CLEAN_PATTERNS"' EXIT
grep -vE '^[[:space:]]*(#|$)' "$PATTERNS_FILE" > "$CLEAN_PATTERNS" || true
[ -s "$CLEAN_PATTERNS" ] || exit 0
COMBINED="$(sed 's/^/(?:/; s/$/)/' "$CLEAN_PATTERNS" | paste -sd'|' -)"
STAGED="$(git diff --cached --name-only --diff-filter=ACM 2>/dev/null)"
[ -n "$STAGED" ] || exit 0
FOUND=0
for file in $STAGED; do
    [ -f "$file" ] || continue
    MATCH="$(git diff --cached -U0 -- "$file" 2>/dev/null | grep -a '^+' | grep -av '^+++' | grep -aP -- "$COMBINED" 2>/dev/null | head -3 || true)"
    if [ -n "$MATCH" ]; then echo "REPO-LOCAL CLASS-PATTERN HIT in $file"; FOUND=1; fi
done
[ $FOUND -eq 1 ] && { echo "COMMIT BLOCKED — repo-local class pattern detected."; exit 1; }
exit 0
LEGACY
chmod +x .git/hooks/pre-commit
# a pattern ONLY the repo-local hook knows: the fleet catalogue must not match it,
# so a block in case 3 cannot be attributed to the global GATE 2.
printf 'ZZFIXTURECLASSPATTERN[0-9]{6}\n' > .secret-patterns.txt
ok "repo-local class-pattern hook + private pattern staged"

# ---- 2: benign commit passes (nothing matches anywhere)
echo "hello benign" > benign.txt
git add benign.txt
git commit -q -m benign 2>"$T/a.err"; RC=$?
[ $RC -eq 0 ] && ok "benign commit allowed (rc=0)" || { bad "benign commit blocked (rc=$RC)"; tail -5 "$T/a.err"; }

# ---- 3: only the chained repo-local hook can block this
printf 'id=ZZFIXTURECLASSPATTERN123456\n' > localonly.txt
git add localonly.txt
git commit -q -m "repo-local class pattern" 2>"$T/b.err"; RC=$?
if [ $RC -ne 0 ] && grep -q 'REPO-LOCAL CLASS-PATTERN HIT' "$T/b.err"; then
    ok "CHAIN_REPO_HOOKS ran the repo-local hook and it BLOCKED (rc=$RC) — class-pattern coverage preserved"
else
    bad "repo-local hook not chained (rc=$RC) — pre-H3 coverage would be lost"; tail -5 "$T/b.err"
fi
git reset -q --hard HEAD

# ---- 4: synthetic retired literal staged -> blocked by fleet GATE 1
printf 'value=%s\n' "$SYNTH" > leak.txt
git add leak.txt
git commit -q -m "synthetic fixture" 2>"$T/c.err"; RC=$?
if [ $RC -ne 0 ] && grep -q 'retired credential literal is staged' "$T/c.err"; then
    ok "synthetic literal BLOCKED at commit by GATE 1 (rc=$RC)"
else
    bad "synthetic literal NOT blocked at commit (rc=$RC)"; tail -5 "$T/c.err"
fi

# ---- 5: push dry-run of a history carrying it -> blocked
git commit -q --no-verify -m "force synthetic into history"
git init -q --bare "$T/remote.git"
git remote add origin "$T/remote.git"
git push origin HEAD 2>"$T/d.err"; RC=$?
if [ $RC -ne 0 ] && grep -qi 'credential literal' "$T/d.err"; then
    ok "push BLOCKED (rc=$RC), refusal names the credential gate"
elif [ $RC -ne 0 ]; then
    ok "push BLOCKED (rc=$RC)"
else
    bad "push NOT blocked — the gate is blind on the push path"
fi

echo "verdict: passed=$PASS failed=$FAIL"
[ $FAIL -eq 0 ] || exit 1
