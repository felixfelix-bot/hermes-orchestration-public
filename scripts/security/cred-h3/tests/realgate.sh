#!/usr/bin/env bash
# realgate.sh — end-to-end proof through the REAL global git config (no stubs,
# no GIT_CONFIG_GLOBAL override): the fleet hooks must refuse a local commit and a
# local push that carry a retired credential literal, and still allow clean work.
set -uo pipefail
WS=/tmp/realgate
# t_65604182 (review finding 10): the hooks dir is a knob, so this harness can
# prove a revision BEFORE it is deployed — run it with GIT_HOOKS_DIR=<staged set>
# and GIT_CONFIG_GLOBAL=<scratch config whose core.hooksPath is that stage>.
HOOKS="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
TBL="$HOOKS/cred-needles.txt"
PASS=0; FAIL=0
ok()  { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }

echo "== global git config =="
HP=$(git config --global core.hooksPath || true)
echo "      core.hooksPath = '${HP:-<unset>}'"
[ -n "$HP" ] && ok "a global hooksPath IS configured (hooks are live)" \
             || bad "global core.hooksPath is unset — the fleet hooks are DORMANT"
[ -x "$HP/pre-commit" ] && ok "pre-commit hook present and executable at $HP" || bad "no executable pre-commit at $HP"
[ -x "$HP/pre-push" ] && ok "pre-push hook present and executable at $HP" || bad "no executable pre-push at $HP"

rm -rf "$WS"; mkdir -p "$WS"; cd "$WS" || exit 2
git init -q --bare "$WS/rem.git"
git init -q -b master "$WS/repo" >/dev/null
cd "$WS/repo" || exit 2
git remote add origin "$WS/rem.git"
python3 - "$TBL" "$WS/repo" <<'PY'
import subprocess, sys
tbl, repo = sys.argv[1], sys.argv[2]
lit = None
for line in open(tbl):
    if line.startswith('#') or not line.strip():
        continue
    rid, val = line.rstrip('\n').split('\t', 1)
    if rid == 'masterpwd':
        lit = val
assert lit, 'masterpwd rule missing'
open(repo + '/clean.txt', 'w').write('ordinary prose, no credentials\n')
open(repo + '/leak.txt', 'w').write('SUDO_PASSWORD="%s"\n' % lit)
print('fixtures ready (values withheld)')
PY

G="git -c user.name=realgate -c user.email=realgate@localhost"

echo "== 1: clean commit through the real hooks (must be allowed) =="
$G add clean.txt
S=$(date +%s.%N)
$G commit -q -m "clean commit" >"$WS/c1" 2>&1; RC=$?
E=$(date +%s.%N)
chk() { if [ "$2" = "$3" ]; then ok "$1 (rc=$2)"; else bad "$1 (want rc=$3, got $2)"; fi }
chk "clean commit allowed" $RC 0
echo "      hook cost for one commit: $(python3 -c "print(f'{$E-$S:.2f}s')")"

echo "== 2: commit carrying a retired literal (must be REFUSED) =="
$G add leak.txt
$G commit -m "leaky commit" >"$WS/c2" 2>&1; RC=$?
[ "$RC" -ne 0 ] && ok "commit REFUSED (rc=$RC)" || bad "commit carrying a literal was ALLOWED"
grep -q 'CRED-GATE' "$WS/c2" && ok "refusal names CRED-GATE" || bad "refusal message missing"
[ -z "$(git rev-list --all -- leak.txt 2>/dev/null)" ] && ok "no commit object created for the leak" || bad "leak landed in the object store"
$G reset -q -- leak.txt

echo "== 3: clean push to a local remote (must be allowed) =="
$G push -q origin master >"$WS/p1" 2>&1; RC=$?
chk "clean push allowed" $RC 0
[ "$(git rev-parse master)" = "$(git -C "$WS/rem.git" rev-parse master 2>/dev/null)" ] \
    && ok "remote advanced to the local HEAD" || bad "remote HEAD does not match"

echo "== 4: push whose TIP TREE carries a literal (must be REFUSED) =="
# build the dirty commit with --no-verify on purpose: this models the real
# residue state (a branch whose commit carries the value), and we want to know
# whether the PUSH gate catches it.
$G add leak.txt
$G commit -q --no-verify -m "leaky commit (bypasses pre-commit)" >"$WS/c4" 2>&1
$G push origin master >"$WS/p4" 2>&1; RC=$?
[ "$RC" -ne 0 ] && ok "push REFUSED (rc=$RC)" || bad "push of a literal-carrying tree was ALLOWED"
grep -q 'CRED-GATE\|retired credential literal' "$WS/p4" && ok "push refusal explains itself" || bad "push refusal message missing"
[ "$(git -C "$WS/rem.git" rev-parse master)" = "$(git rev-parse master~1)" ] \
    && ok "remote did NOT advance (nothing published)" || bad "remote advanced despite the leak"

echo "== 5: leak check on this harness's own output =="
if grep -qF -f <(grep -v '^#' "$TBL" | cut -f2) "$WS"/c2 "$WS"/p4 2>/dev/null; then
    bad "a literal value appeared in the refusal output"
else
    ok "no literal value in the refusal output"
fi

# ---------------------------------------------------------------- 6: class scan
# t_0d27779f, through the REAL global config: the PRE-EXISTING class scan used to
# print the matched line verbatim (it reproduced the value on refusal) and used to
# grep the whole `git log -p <range>`, so it refused any branch whose HISTORY
# merely touched an old doc. §6/§7 measure both halves and that the value never
# appears in what the hook prints; §8 measures fail-closed.
AKIA="AKIA""QZ7PLMN2VXR4B8YT"
AKIA2="AKIA""3NXH7WVQ2LKPDZR5"
CLEAN="$WS/repo/clean.txt"          # written by the fixture step above
FP1='api_key = os.environ.get("OLLAMA_CLOUD_API_KEY_2", "")'
FP2='Dial +15551234567 during the demo window'
BT=$(printf '\140')   # a literal backtick (kept out of this source so the catalogue's rule cannot match it)
FP3="the old passphrase was ${BT}churn-coyote-twin-alpha-celery-peace${BT}"

echo "== 6: class scan — a range ADDING a class-shaped credential (must be REFUSED, value withheld) =="
rm -rf "$WS/repo2" "$WS/rem2.git"
git init -q --bare "$WS/rem2.git"
git init -q -b master "$WS/repo2"
cd "$WS/repo2" || exit 2
git remote add origin "$WS/rem2.git"
cp "$CLEAN" clean.txt && $G add clean.txt && $G commit -q -m "R0 clean"
$G push -q origin master >"$WS/p20" 2>&1
chk "clean baseline push allowed" $? 0
R0="$(git rev-parse HEAD)"

printf 'aws_access_key_id = "%s"\n' "$AKIA" > cls.txt
$G add cls.txt
$G commit -q -m "would stage a class-shaped credential" >"$WS/c20" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "staging a class-shaped credential REFUSES the commit (rc=$RC)" || bad "staged class secret was ALLOWED"
grep -qF "$AKIA" "$WS/c20" && bad "the matched VALUE appears in the commit refusal" \
    || ok "  matched value withheld from the commit refusal"
grep -q 'sha256/12=' "$WS/c20" && ok "  finding carries a sha256/12 fingerprint" || bad "  no fingerprint in the refusal"
$G reset -q -- cls.txt && rm -f cls.txt

# 6a: historic leak (already published) then a REMOVAL-only commit -> must be allowed
printf 'aws_access_key_id = "%s"\n' "$AKIA" > leakr.txt
$G add leakr.txt && $G commit -q --no-verify -m "L6 historic leak (already published)"
$G push -q --no-verify origin master >"$WS/p21" 2>&1
chk "setup: historic leak pushed with hooks bypassed" $? 0
printf 'ordinary replacement text\n' > leakr.txt
$G add leakr.txt && $G commit -q --no-verify -m "L7 drop the historic leak (tip tree clean)"
git cat-file -p HEAD:leakr.txt | grep -qF "$AKIA" && bad "setup: tip tree still carries the value" || ok "setup: tip tree is clean"
$G push origin master >"$WS/p22" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "a removal-only range pushes clean (ADDED LINES ONLY)" \
    || { bad "a REMOVED line was reported as a finding (rc=$RC)"; sed -n 1,10p "$WS/p22" | sed 's/^/      /'; }
R1="$(git rev-parse HEAD)"

# 6b: ADD the class secret in the range -> refused, fingerprint only, remote safe
printf 'aws_access_key_id = "%s"\n' "$AKIA2" > cls2.txt
$G add cls2.txt && $G commit -q --no-verify -m "L8 add a class-shaped credential in the range"
$G push origin master >"$WS/p23" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "a range ADDING a class-shaped credential REFUSES the push (rc=$RC)" \
    || bad "class-shaped secret in a range was ALLOWED"
grep -qF "$AKIA2" "$WS/p23" && bad "the matched VALUE appears in the push refusal" \
    || ok "  matched value withheld from the push refusal"
grep -q 'SECRET-CLASS' "$WS/p23" && ok "  refusal is attributed to the class scan" || bad "  wrong refusal path"
[ "$(git --git-dir="$WS/rem2.git" rev-parse master)" = "$R1" ] \
    && ok "  remote did NOT advance" || bad "  remote advanced despite the finding"
$G reset -q --hard "$R1"

echo "== 7: the historical false-positive classes push CLEAN with hooks ON =="
printf '%s\n%s\n%s\n' "$FP1" "$FP2" "$FP3" > fp.txt
$G add fp.txt && $G commit -q --no-verify -m "L9 docs history quoting the old classes"
$G push origin master >"$WS/p24" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "the false-positive classes no longer block a push (rc=0)" \
    || { bad "a legitimate push is still refused (rc=$RC)"; sed -n 1,12p "$WS/p24" | sed 's/^/      /'; }
grep -q 'ADVISORY in push range' "$WS/p24" && ok "  the advisory-shaped class is still reported" || bad "  no advisory report"
R2="$(git rev-parse HEAD)"
git --git-dir="$WS/rem2.git" rev-parse master | grep -q "$R2" && ok "  remote advanced to the pushed tip" || bad "  remote did not advance"
# anti-vacuity: arm every pattern and the same shape must be refused
printf '%s\n' "$FP3" > fp2.txt
$G add fp2.txt && $G commit -q --no-verify -m "L10 the same shell shape again"
HERMES_LEGACY_RANGE_BLOCK=all $G push origin master >"$WS/p25" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "legacy tiering is load-bearing: =all refuses the same shape (rc=$RC)" \
    || bad "LEGACY_RANGE_BLOCK=all did not refuse — §7 proves nothing"

echo "== 8: class scan fails CLOSED when the catalogue is unusable =="
CATALOGUE="$HOOKS/secret-patterns.txt"
restore_catalogue() {
    [ -f "$CATALOGUE.hidden" ] && mv -f "$CATALOGUE.hidden" "$CATALOGUE"
    [ -f "$WS/cat.bak" ] && cp -p "$WS/cat.bak" "$CATALOGUE"
    return 0
}
trap restore_catalogue EXIT
cp -p "$CATALOGUE" "$WS/cat.bak"
mv "$CATALOGUE" "$CATALOGUE.hidden"
cp "$CLEAN" fc.txt && $G add fc.txt
$G commit -q -m "commit while the catalogue is missing" >"$WS/c25" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "commit refused while the catalogue is unreadable (fail-closed, rc=$RC)" || bad "commit allowed with no catalogue"
grep -q 'class-pattern scan unusable' "$WS/c25" && ok "  refusal says the scan is unusable" || bad "  wrong refusal message"
$G push origin master >"$WS/p26" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "push refused while the catalogue is unreadable (rc=$RC)" || bad "push allowed with no catalogue"
grep -q 'fail-closed' "$WS/p26" && ok "  push refusal says fail-closed" || bad "  push refusal message missing"
restore_catalogue
cmp -s "$CATALOGUE" "$WS/cat.bak" && ok "  catalogue restored byte-identical" || bad "  catalogue NOT restored"
$G reset -q -- fc.txt && rm -f fc.txt

echo "== 5b: leak check (needles AND the class fixtures) over every refusal above =="
LEAK=0
grep -qF -f <(grep -v '^#' "$TBL" | cut -f2) "$WS"/c2 "$WS"/p4 "$WS"/c20 "$WS"/p22 "$WS"/p23 "$WS"/c25 "$WS"/p26 2>/dev/null \
    && { bad "a retired literal appeared in refusal output"; LEAK=1; }
grep -qF -e "$AKIA" -e "$AKIA2" "$WS"/c20 "$WS"/p22 "$WS"/p23 "$WS"/c25 "$WS"/p26 2>/dev/null \
    && { bad "a class value appeared in refusal output"; LEAK=1; }
[ "$LEAK" -eq 0 ] && ok "no needle and no class value in any refusal output"

echo ""
echo "== summary: $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
