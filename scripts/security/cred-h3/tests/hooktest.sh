#!/usr/bin/env bash
# hooktest.sh — hermetic proof for the CRED-H3 literal gate + CRED-H3b class scan.
#
# Proves, with the REAL hooks installed and REAL git invocations (nothing mocked):
#   1  every DoD literal class blocks in --text mode, and output never leaks it
#   2  a local commit carrying a rotated literal is REFUSED
#   3  a local PUSH whose tip tree still carries one is REFUSED
#   4  a local PUSH whose new commit ADDS one is REFUSED
#   5  a clean commit/push is still ALLOWED (the gate is not a blanket block)
#   6  the gate FAILS CLOSED when its needle table is missing/truncated/tampered
#   7  repo-local hooks are CHAINED, not silently disabled, by the global path
#   8  the legacy CLASS scan reports fingerprints only — never the matched value
#      (t_0d27779f) — and only ever reports ADDED lines of a pushed range
#   9  the historical false-positive classes (env lookups, bare phone numbers,
#      hyphenated prose) no longer block a legitimate push; §9c proves the
#      advisory TIER is load-bearing rather than the assertion being vacuous
#  10  the class scan FAILS CLOSED on an unreadable catalogue / invalid PCRE
#  11  LEGACY_RANGE_BLOCK=none is report-only and does NOT weaken GATE 1
#  12  the allowlist is loaded WHOLE (plain `sort -u` silently dropped entries by
#      locale collation, so a scanner's own quoted rule text was not suppressed)
#  13  a NEW remote ref is judged on the commits the push INTRODUCES, not on the
#      last 50 commits (published history cannot refuse a legitimate push), and
#      that narrowing still refuses a genuine introduction
#  14  the repo's own vendored hook copy has NOT drifted from the gate it chains
#  15  a finding that cannot be fingerprinted (no sha256sum / a malformed digest)
#      REFUSES the commit and the push instead of printing an empty `sha256/12=`
#      — the report IS the fingerprint (t_65604182)
#  16  the class-scan temp file (which holds ADDED LINE TEXT verbatim) does not
#      survive a KILLED run, and the cleanup does not break the normal path
#      (t_65604182)
# Knob: GIT_HOOKS_DIR — the hooks dir to exercise (same knob install-cred-gate.sh
# uses), so a revision can be proven BEFORE it is deployed.
# Prints NO literal values anywhere.
set -uo pipefail

# Scratch area: mktemp by default, so this harness stays runnable after the card's
# scratch workspace is reclaimed. Override with CRED_HOOKTEST_WS (that dir IS wiped).
WS="${CRED_HOOKTEST_WS:-$(mktemp -d "${TMPDIR:-/tmp}/cred-hooktest.XXXXXX")}"
# The deployed hooks dir. $GIT_HOOKS_DIR is the SAME knob install-cred-gate.sh
# uses (`DST="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"`), so this harness can be pointed
# at a staged install to prove a revision BEFORE it is deployed — and stops being
# a hardcoded /home/<user> path on other fleet hosts (t_65604182, review finding 10).
HOOKS="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
# absolute path to THIS harness dir, captured before any test cds elsewhere (§14)
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATE="$HOOKS/cred_gate.sh"
TBL="$HOOKS/cred-needles.txt"
PASS=0; FAIL=0

ok()  { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }
chk() { if [ "$2" = "$3" ]; then ok "$1 (rc=$2)"; else bad "$1 (want rc=$3, got $2)"; fi }
expect_block() {  # $1=label $2=rc $3=outfile
    if [ "$2" -ne 0 ]; then ok "$1 (rc=$2)"; else bad "$1 (was ALLOWED)"; fi
    grep -q 'CRED-GATE' "$3" && ok "  refusal names CRED-GATE" || bad "  refusal message missing"
}

[ -n "${CRED_HOOKTEST_WS:-}" ] && rm -rf "$WS"
mkdir -p "$WS"
cd "$WS"

python3 - "$TBL" "$WS" <<'PY'
import sys
tbl, ws = sys.argv[1], sys.argv[2]
by = {}
for line in open(tbl):
    if line.startswith('#') or not line.strip():
        continue
    rid, lit = line.rstrip('\n').split('\t', 1)
    by[rid] = lit
open(f"{ws}/n_pwd.txt",  'w').write(f"LOGIN_PASSWORD={by['masterpwd']}\n")
open(f"{ws}/n_nsec.txt", 'w').write(f"// nsec: {by['nsec1']}\n")
open(f"{ws}/n_hex.txt",  'w').write(f"private_key_hex: {by['nsec1hex']}\n")
open(f"{ws}/n_api.txt",  'w').write(f"ROUTSTRD_API_KEY={by['ROUTSTRD_API_KEY']}\n")
open(f"{ws}/clean.txt",  'w').write("ordinary prose, no credentials\n")
print(f"fixtures prepared from {len(by)} needles (values withheld from all output)")
PY

# ---------------------------------------------------------------- 1: gate units
echo "== 1: cred_gate.sh literal classes =="
"$GATE" --text "$WS/clean.txt" --quiet >"$WS/o0" 2>&1
chk "clean file passes (--text)" $? 0

for pair in "n_pwd.txt:masterpwd" "n_nsec.txt:nsec1" "n_hex.txt:nsec1hex" "n_api.txt:ROUTSTRD_API_KEY"; do
    f="${pair%%:*}"; rid="${pair##*:}"
    "$GATE" --text "$WS/$f" --quiet >"$WS/o_$f" 2>&1
    chk "blocks $f" $? 1
    grep -q "id=$rid" "$WS/o_$f" && ok "  reports id=$rid" || bad "  wrong/missing id (want $rid)"
done
# no literal may appear in the gate's own output
python3 - "$TBL" "$WS" <<'PY'
import sys, glob, os
tbl, ws = sys.argv[1], sys.argv[2]
lits = [l.split('\t', 1)[1].rstrip('\n') for l in open(tbl)
        if not l.startswith('#') and l.strip()]
bad = []
for p in glob.glob(f"{ws}/o*"):
    blob = open(p, 'rb').read()
    for lit in lits:
        if lit.encode() in blob:
            bad.append(os.path.basename(p))
print("LEAKCHECK " + ("FAIL " + ",".join(sorted(set(bad))) if bad else "PASS (no literal in gate output)"))
PY

echo "== 1b: directory mode (--path) =="
mkdir -p "$WS/dirtest" && cp "$WS/clean.txt" "$WS/dirtest/" && cp "$WS/n_hex.txt" "$WS/dirtest/"
"$GATE" --path "$WS/dirtest" --quiet >"$WS/o_path" 2>&1
chk "directory carrying a literal blocks (--path)" $? 1
rm -f "$WS/dirtest/n_hex.txt"
"$GATE" --path "$WS/dirtest" --quiet >"$WS/o_path2" 2>&1
chk "clean directory passes (--path)" $? 0

# ---------------------------------------------------------------- 2: real git
echo "== 2: real git commit/push through the installed hooks =="
export GIT_CONFIG_GLOBAL="$WS/gitconfig"
git config --file "$GIT_CONFIG_GLOBAL" user.name  "cred-gate-test"
git config --file "$GIT_CONFIG_GLOBAL" user.email "cred-gate-test@localhost"
git config --file "$GIT_CONFIG_GLOBAL" init.defaultBranch main
git config --file "$GIT_CONFIG_GLOBAL" core.hooksPath "$HOOKS"      # fleet activation
git config --file "$GIT_CONFIG_GLOBAL" commit.gpgsign false

git init -q "$WS/repo" && cd "$WS/repo"
git init -q --bare "$WS/remote.git"
git remote add origin "$WS/remote.git"

cp "$WS/clean.txt" clean.txt && git add clean.txt
git commit -q -m "C0 clean" >"$WS/c0" 2>&1
chk "clean commit allowed (hooks live)" $? 0
git push -q origin main >"$WS/p0" 2>&1
chk "clean initial push allowed" $? 0
C0="$(git rev-parse HEAD)"

# 2a: commit blocked
cp "$WS/n_pwd.txt" leak.txt && git add leak.txt
git commit -q -m "would leak retired password" >"$WS/c1" 2>&1
RC=$?
expect_block "commit carrying retired login password REFUSED" "$RC" "$WS/c1"
git log --oneline | grep -q 'would leak' && bad "  leaked commit landed in history" || ok "  no commit object created"
git rm -q --cached leak.txt && rm -f leak.txt

# 2b: push blocked by TREE scan (leak committed with --no-verify)
cp "$WS/n_hex.txt" leak2.txt && git add leak2.txt
git commit -q --no-verify -m "L1 leak added with hooks bypassed"
git push origin main >"$WS/p1" 2>&1
RC=$?
expect_block "push of tree carrying nsec HEX REFUSED" "$RC" "$WS/p1"
grep -q 'tree being pushed' "$WS/p1" && ok "  TREE scan fired (1a)" || bad "  tree scan did not fire"
git --git-dir="$WS/remote.git" rev-parse --verify -q main >/dev/null \
    && { [ "$(git --git-dir="$WS/remote.git" rev-parse main)" = "$C0" ] && ok "  remote still at C0" || bad "  remote advanced"; } \
    || bad "  remote branch missing"

# 2c: a clean commit pushes fine again (gate is not a blanket block)
git reset -q --hard "$C0"
cp "$WS/clean.txt" more.txt && git add more.txt
git commit -q -m "C1 clean again"
git push -q origin main >"$WS/p2" 2>&1
chk "clean commit+push after the leak is allowed" $? 0
C1="$(git rev-parse HEAD)"

# 2d: push blocked by RANGE scan — tip tree clean, literal only in the range
cp "$WS/n_api.txt" leak3.txt && git add leak3.txt
git commit -q --no-verify -m "L2 leak added in range only"
git rm -q leak3.txt && git commit -q --no-verify -m "L3 leak removed again (tip tree clean)"
git ls-tree -r --name-only HEAD | grep -q leak3 && bad "  test setup: tip tree still carries the file" || ok "  test setup: tip tree is clean"
git push origin main >"$WS/p3" 2>&1
RC=$?
expect_block "push whose RANGE adds an API key REFUSED (tip tree clean)" "$RC" "$WS/p3"
grep -q 'ADDS' "$WS/p3" && ok "  RANGE scan fired (1b)" || bad "  range scan did not fire"
grep -q 'tree being pushed' "$WS/p3" && bad "  mis-attributed to the tree scan" || ok "  correctly attributed to the range scan"

# ---------------------------------------------------------------- 3: fail closed
echo "== 3: fail-closed behaviour =="
# The "missing table" probe points the gate at a path that does not exist
# ($CRED_GATE_NEEDLES, which cred_gate.sh already honours) instead of moving the
# DEPLOYED table aside: a probe must not be able to leave the host's gate failing
# closed if the harness is killed mid-section (t_65604182, review finding 9).
MISSING_TBL="$WS/needles.missing"; rm -f "$MISSING_TBL"
CRED_GATE_NEEDLES="$MISSING_TBL" "$GATE" --text "$WS/clean.txt" --quiet >"$WS/o5" 2>&1
chk "missing needle table => fail closed" $? 2
cp "$WS/clean.txt" fc.txt && git add fc.txt
CRED_GATE_NEEDLES="$MISSING_TBL" git commit -q -m "commit with no table" >"$WS/c3" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "pre-commit refuses while table is missing (fail-closed, rc=$RC)" || bad "commit allowed with missing table"
grep -qi 'fail-closed' "$WS/c3" && ok "  message says fail-closed" || bad "  message missing"
git reset -q -- fc.txt && rm -f fc.txt
[ -s "$TBL" ] && ok "  the deployed needle table was never moved by the probe" \
    || bad "  the deployed needle table is missing after the probe"

head -c 200 "$TBL" > "$WS/short.tbl"
CRED_GATE_NEEDLES="$WS/short.tbl" "$GATE" --text "$WS/clean.txt" --quiet >"$WS/o6" 2>&1
chk "truncated needle table => fail closed" $? 2

cp "$TBL" "$WS/tampered.tbl"; printf 'zz-bogus\tdeadbeefdeadbeef\n' >> "$WS/tampered.tbl"
CRED_GATE_NEEDLES="$WS/tampered.tbl" "$GATE" --text "$WS/clean.txt" --quiet >"$WS/o7" 2>&1
chk "sha-mismatched needle table => fail closed" $? 2

# ---------------------------------------------------------------- 4: chaining
echo "== 4: repo-local hooks survive the global hooksPath (chaining) =="
git reset -q --hard "$C1"
mkdir -p .git/hooks
printf '#!/usr/bin/env bash\necho "REPO-LOCAL-PRE-COMMIT-RAN"\nexit 0\n' > .git/hooks/pre-commit
chmod +x .git/hooks/pre-commit
cp "$WS/clean.txt" chain.txt && git add chain.txt
git commit -q -m "chain test" >"$WS/c4" 2>&1
chk "commit passes when repo hook is clean (rc=$?)" $? 0
grep -q 'REPO-LOCAL-PRE-COMMIT-RAN' "$WS/c4" && ok "  repo-local pre-commit DID run" || bad "  repo-local pre-commit was skipped"

printf '#!/usr/bin/env bash\necho "REPO-LOCAL-PRE-PUSH-RAN"\nexit 7\n' > .git/hooks/pre-push
chmod +x .git/hooks/pre-push
git push origin main >"$WS/p4" 2>&1
RC=$?
# NOTE (measured, probe_exit.sh): git normalises ANY non-zero pre-push outcome to
# `git push` rc=1, so the contract to assert is "push aborted + repo hook ran".
[ "$RC" -ne 0 ] && ok "push aborted when the chained repo hook failed (rc=$RC)" || bad "push succeeded despite repo hook exit 7"
grep -q 'REPO-LOCAL-PRE-PUSH-RAN' "$WS/p4" && ok "  repo-local pre-push DID run" || bad "  repo-local pre-push was skipped"
grep -q 'failed to push' "$WS/p4" && ok "  git reported the aborted push" || bad "  no push-abort message"
# leave no repo-local hook behind: every later section must exercise the FLEET
# hooks alone (a stale exit-7 repo hook makes the §6/§7 pushes fail for the
# wrong reason and mis-attributes the gate)
rm -f .git/hooks/pre-commit .git/hooks/pre-push

# ---------------------------------------------------------------- 5: allowlist
echo "== 5: allowlist entries that begin with '-' are honoured (GATE 2) =="
# Regression (found while committing this card): the allowlist matcher called
# `grep -qF "$allowed"` with no -e, so an entry beginning with '-' — exactly the
# '-----BEGIN [A-Z ]*PRIVATE KEY' pattern text the fleet scanners must quote —
# was read by grep as an OPTION, exited 2, and the entry was silently inert. The
# hooks then blocked their own pattern catalogue and the gate could never be
# committed by the machine it protects. Both properties are asserted here: the
# pattern text stays quiet, and the entry does NOT blind the literal gate.
git reset -q --hard "$C1"
printf '%s\n' "    '-----BEGIN [A-Z ]*PRIVATE KEY'" > pem.txt
git add pem.txt
git commit -q -m "pattern text, not a key" >"$WS/c5" 2>&1
chk "pattern-catalogue text is not a false positive" $? 0
grep -q 'unrecognized option' "$WS/c5" && bad "  allowlist matcher mis-parses a '-'-leading entry" \
    || ok "  no grep option mis-parse"
grep -q 'BLOCKED' "$WS/c5" && bad "  commit blocked => allowlist entry is inert" \
    || ok "  the '-'-leading allowlist entry took effect"

cp "$WS/n_pwd.txt" pem2.txt && git add pem2.txt
git commit -q -m "pattern text AND a retired literal" >"$WS/c6" 2>&1
expect_block "pattern-text allowlist does not blind the literal gate" "$?" "$WS/c6"
git reset -q --hard "$C1"

# ---------------------------------------------------------------- 6: md table heuristic
echo "== 6: markdown-table heuristic (GATE 2) — new content only, words are not secrets =="
# Root cause found on t_9388d148 (PlebeianApp/market PR #1343): the heuristic
# scanned EVERY line of a staged markdown file as soon as ONE row mentioned a
# credential word, so a docs-only commit was refused because of PRE-EXISTING
# table cells (`NDKCashuWallet`, `NDKZapper`, `master`, `subscribe`, ...). Two
# properties are asserted: pre-existing cells and identifier-shaped values never
# block, and a genuinely secret-shaped value ADDED to such a table still does.
git reset -q --hard "$C1"
cat > notes.md <<'MD'
# Notes

| Item | credential / password | Notes |
|------|----------------------|-------|
| adapter | `NDKCashuWallet` | wraps `NDKZapper` |
| relay | `auctions-surface` | `ndkStore` |
| ref | `PlebeianApp/market#1005` | `master` |
MD
git add notes.md
git commit -q -m "docs: credential table of identifiers" >"$WS/c7" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "identifier-shaped table cells are not false positives" \
    || { bad "identifier-shaped table cells BLOCKED a docs commit"; sed -n 1,6p "$WS/c7" | sed 's/^/      /'; }
git push -q origin main >"$WS/p5" 2>&1
chk "that table also pushes (tree scan clean)" $? 0

printf '\n<!-- unrelated trailing note -->\n' >> notes.md
git add notes.md
git commit -q -m "docs: unrelated edit" >"$WS/c8" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "docs-only edit beside pre-existing table cells is allowed" \
    || { bad "PRE-EXISTING table cells blocked an unrelated docs edit"; sed -n 1,6p "$WS/c8" | sed 's/^/      /'; }

printf '\n| leaked | `Zq4!kLm9xP2` | ADDED row |\n' >> notes.md
git add notes.md
git commit -q -m "docs: add a secret-shaped value" >"$WS/c9" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "a NEW password-shaped value is still refused (rc=$RC)" \
    || bad "secret-shaped value in a credential table was ALLOWED"
grep -q 'COMMIT BLOCKED' "$WS/c9" && ok "  refusal is attributed to GATE 2" || bad "  wrong refusal path"
git reset -q --hard "$C1"
# §6 pushed the identifier table, so rewind the test remote too: §7 must start
# from a fast-forwardable state or every later push fails for the wrong reason.
git push -q --no-verify --force origin "$C1:main" >"$WS/p5b" 2>&1
chk "  test remote reset behind the §7 baseline" $? 0

# ---------------------------------------------------------------- 7: cred-exempt policy
echo "== 7: cred-exempt.txt — one rule id x one path, never --range =="
# A file whose PURPOSE is to carry the literal (purge list / fixture table) can
# never be clean, so the tree scan is exempted for exactly that id x path pair.
# The exemption must be (a) announced, (b) auditable via --no-exempt, and
# (c) unable to let an ADDED literal through the range scan.
mkdir -p e2e
cp "$WS/n_hex.txt" e2e/purge-list.txt
git add e2e/purge-list.txt
git commit -q --no-verify -m "L4 purge list carries the key it deletes (historic)"
git push -q --no-verify origin main >"$WS/p6" 2>&1
chk "setup: the carrier entered history via the documented bypass" $? 0
cmp -s e2e/purge-list.txt "$WS/n_hex.txt" && ok "  setup: carrier really carries the literal" || bad "  setup: fixture not in place"

# an unrelated later commit on that branch: no exemption exists -> tree scan refuses
cp "$WS/clean.txt" later.txt && git add later.txt
git commit -q -m "C2 unrelated docs commit" >"$WS/c10" 2>&1
chk "  unrelated commit is allowed (only the PUSH is at stake)" $? 0
git push origin main >"$WS/p7" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "unrelated push refused while the tree carries it (rc=$RC)" \
    || bad "unrelated push allowed with no exemption"
grep -q 'tree being pushed' "$WS/p7" && ok "  attributed to the tree scan" || bad "  wrong gate fired"
grep -q 'cred-exempt.txt' "$WS/p7" && ok "  refusal points at the exemption policy" || bad "  refusal does not mention cred-exempt.txt"

# the same push, with the scoped exemption: passes, loudly
printf 'nsec1hex\te2e/purge-list.txt\tt_hooktest\tpurge list carries the key whose events it deletes\n' > "$WS/exempt.txt"
CRED_GATE_EXEMPT="$WS/exempt.txt" git push origin main >"$WS/p8" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "exempted id x path lets the unrelated push through (rc=0)" \
    || { bad "exemption did not apply"; sed -n 1,8p "$WS/p8" | sed 's/^/      /'; }
# the hooks call the gate with --quiet, which keeps stdout clean but still
# announces on stderr that a policy applied
grep -q 'suppressed by the cred-exempt path policy' "$WS/p8" \
    && ok "  suppressed hit is announced (stderr, --quiet)" || bad "  suppression is silent"

# without --quiet the gate names each suppressed pair and counts them
CRED_GATE_EXEMPT="$WS/exempt.txt" "$GATE" --tree HEAD >"$WS/o9" 2>&1
chk "  direct gate run over the carrier tree passes" $? 0
grep -q 'exempt: id=nsec1hex path=e2e/purge-list.txt' "$WS/o9" \
    && ok "  per-pair suppression is named" || bad "  suppression is not named"
grep -q 'policy-exempted' "$WS/o9" && ok "  clean line reports the exempted count" || bad "  no exempted count reported"

CRED_GATE_EXEMPT="$WS/exempt.txt" "$GATE" --tree HEAD --no-exempt --quiet >"$WS/o8" 2>&1
chk "  --no-exempt re-audits the same tree (raw gate still fails)" $? 1
grep -q "id=nsec1hex" "$WS/o8" && ok "  re-audit names the rule id" || bad "  re-audit missing the rule id"

cat "$WS/n_hex.txt" >> e2e/purge-list.txt
git add e2e/purge-list.txt
git commit -q --no-verify -m "L5 ADD the literal inside the exempt path"
CRED_GATE_EXEMPT="$WS/exempt.txt" git push origin main >"$WS/p9" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "an ADDED literal is refused even inside an exempt path (rc=$RC)" \
    || bad "exemption leaked into the range scan"
grep -q 'ADDS' "$WS/p9" && ok "  attributed to the range scan" || bad "  wrong gate fired"
git reset -q --hard "$C1"

echo ""
echo "== 8: legacy class scan reports FINGERPRINTS ONLY (t_0d27779f) =="
# The refusal text lands in terminals, `tee` logs, cron transcripts and Signal
# wraps. The literal gate always withheld the value; the PRE-EXISTING class scan
# printed the matched line verbatim, so a refusal reproduced the value it named.
# §8 asserts the class scan names pattern id + sha256/12 + file + line and never
# the matched text, on BOTH sides (staged content, pushed range).
CATALOGUE="$HOOKS/secret-patterns.txt"
AKIA="AKIA""QZ7PLMN2VXR4B8YT" # synthetic, pattern-shaped, not a key
AKIA2="AKIA""3NXH7WVQ2LKPDZR5" # second synthetic value
AKIA3="AKIA""9MDT4WQZ6RHX2VNP" # third, for the report-only pass
if grep -qF -e "$AKIA" -e "$AKIA2" -e "$AKIA3" "$HOOKS/secret-allowlist.txt" 2>/dev/null; then
    bad "fixture is allowlisted — the redaction assertions would be vacuous"
fi
# hermetic repo2/remote2: §7 force-reset its remote, so its ranges are unusable here
git init -q "$WS/repo2" && cd "$WS/repo2"
git init -q --bare "$WS/remote2.git"
git remote add origin "$WS/remote2.git"
cp "$WS/clean.txt" clean.txt && git add clean.txt && git commit -q -m "R0 clean"
git push -q origin main >"$WS/p19" 2>&1
chk "8 setup: clean baseline push" $? 0
R0="$(git rev-parse HEAD)"

# 8a: class secret STAGED -> commit refused, value withheld
printf 'aws_access_key_id = "%s"\n' "$AKIA" > cls.txt
git add cls.txt
git commit -q -m "would stage a class-shaped credential" >"$WS/c20" 2>&1
RC=$?
# NOTE: expect_block() asserts the LITERAL gate's CRED-GATE banner; a class-scan
# refusal is attributed to the class pass ("COMMIT BLOCKED: Secrets detected ..."),
# so the assertion here is rc + the fingerprint contract instead.
[ "$RC" -ne 0 ] && ok "staging a class-shaped credential REFUSES the commit (rc=$RC)" \
    || bad "staging a class-shaped credential was ALLOWED"
grep -q 'COMMIT BLOCKED' "$WS/c20" && ok "  refusal is attributed to the class scan (GATE 2)" || bad "  wrong refusal path"
grep -qF "$AKIA" "$WS/c20" && bad "  the matched VALUE appears in the commit refusal" \
    || ok "  matched value withheld from the commit refusal"
grep -q 'sha256/12=' "$WS/c20" && ok "  finding carries a sha256/12 fingerprint" || bad "  no fingerprint in refusal"
grep -q 'values withheld' "$WS/c20" && ok "  refusal states that values are withheld" || bad "  no withholding notice"
git rm -q --cached cls.txt && rm -f cls.txt

# 8b: ADDED LINES ONLY — a range that merely REMOVES a class-shaped line is not a
# finding at all, even with every pattern armed (=all). This is the design key the
# old code violated by grepping the whole `git log -p <range>` (context and `-`
# lines included), which made any branch whose history touched an old doc
# unpublishable without --no-verify.
printf 'aws_access_key_id = "%s"\n' "$AKIA" > leakr.txt
git add leakr.txt && git commit -q --no-verify -m "L6 historic leak (models an already-published value)"
git push -q --no-verify origin main >"$WS/p20" 2>&1
chk "8 setup: historic leak pushed with the hooks bypassed" $? 0
R1="$(git rev-parse HEAD)"
printf 'ordinary replacement text\n' > leakr.txt
git add leakr.txt && git commit -q --no-verify -m "L7 remove the historic leak (tip tree clean)"
git show --stat --format= HEAD -- leakr.txt | grep -q leakr.txt && ok "  setup: the removal commit touches the file" || bad "  setup: fixture not in place"
git cat-file -p "HEAD:leakr.txt" | grep -qF "$AKIA" && bad "  setup: tip tree still carries the value" || ok "  setup: tip tree is clean"
HERMES_LEGACY_RANGE_BLOCK=all git push origin main >"$WS/p21" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "removal-only range is not a finding even with LEGACY_RANGE_BLOCK=all (rc=0)" \
    || { bad "a REMOVED line was reported as a finding (rc=$RC)"; sed -n 1,10p "$WS/p21" | sed 's/^/      /'; }
R2="$(git rev-parse HEAD)"

# 8c: ADDING a block-tier class secret in a range -> push refused, value withheld
printf 'aws_access_key_id = "%s"\n' "$AKIA2" > cls2.txt
git add cls2.txt && git commit -q --no-verify -m "L8 add a class-shaped credential in the range"
git push origin main >"$WS/p22" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "a range ADDING a class-shaped credential REFUSES the push (rc=$RC)" \
    || bad "a class-shaped credential added in a range was ALLOWED"
grep -qF "$AKIA2" "$WS/p22" && bad "  the matched VALUE appears in the push refusal" \
    || ok "  matched value withheld from the push refusal"
grep -q 'SECRET-CLASS' "$WS/p22" && ok "  refusal is attributed to the class scan (SECRET-CLASS)" || bad "  wrong refusal path"
grep -q 'sha256/12=' "$WS/p22" && ok "  push finding carries a sha256/12 fingerprint" || bad "  no fingerprint"
[ "$(git --git-dir="$WS/remote2.git" rev-parse main)" = "$R2" ] \
    && ok "  remote did NOT advance" || bad "  remote advanced despite the finding"

echo "== 9: the historical false-positive classes no longer block a pushed range =="
git reset -q --hard "$R2"
FP1='api_key = os.environ.get("OLLAMA_CLOUD_API_KEY_2", "")'
FP2='Dial +15551234567 during the demo window'
BT=$(printf '\140')   # a literal backtick (kept out of this source so the catalogue's rule cannot match it)
FP3="the old passphrase was ${BT}churn-coyote-twin-alpha-celery-peace${BT}"
printf '%s\n%s\n%s\n' "$FP1" "$FP2" "$FP3" > "$WS/fp.txt"
# 9a: pattern level — no BLOCK-tier pattern may match any of the three classes.
# (Behavioural check, so it cannot pass by the push being refused for another
# reason: if a block-tier pattern matched, precise mode would block §9b too.)
if python3 - "$CATALOGUE" "$WS/fp.txt" <<'PY'
import subprocess, sys
cat, fp = sys.argv[1], sys.argv[2]
lines = [l.rstrip('\n') for l in open(fp) if l.strip()]
tier, pats = 'block', []
for l in open(cat):
    l = l.rstrip('\n')
    if l in ('# range:advisory', '# range:block'):
        tier = l.split(':', 1)[1]
        continue
    if not l.strip() or l.startswith('#'):
        continue
    pats.append((tier, l))
blk = [p for t, p in pats if t == 'block']
adv = [p for t, p in pats if t == 'advisory']
hits = [(p, l) for p in blk for l in lines
        if subprocess.run(['grep', '-qP', '--', p], input=l + '\n', text=True).returncode == 0]
print(f"catalogue: {len(blk)} block-tier + {len(adv)} advisory patterns")
for p, l in hits:
    print(f"BLOCK-TIER HIT on false positive: {p!r} matched {l[:60]!r}")
sys.exit(1 if hits else 0)
PY
then
    ok "no block-tier pattern matches any historical false-positive class"
else
    bad "a block-tier pattern still matches a false-positive class"
fi

# 9b: the same classes in a PUSHED RANGE must not block (hooks ON, default knob)
cp "$WS/fp.txt" history-fps.txt
git add history-fps.txt && git commit -q --no-verify -m "L9 docs history quoting the old classes"
git push origin main >"$WS/p23" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "a range adding those classes PUSHES CLEAN with hooks ON (rc=0)" \
    || { bad "a legitimate push is still refused (rc=$RC)"; sed -n 1,12p "$WS/p23" | sed 's/^/      /'; }
grep -q 'ADVISORY in push range' "$WS/p23" \
    && ok "  the advisory-shaped class is still REPORTED, not swallowed" || bad "  no advisory report"
R3="$(git rev-parse HEAD)"

# 9c: anti-vacuity — the advisory TIER is what let 9b through. Arm every pattern
# (=all) and the very same shape must be refused; back to precise it passes again.
printf '%s\n' "$FP3" > history-fps2.txt
git add history-fps2.txt && git commit -q --no-verify -m "L10 the same shell shape again"
HERMES_LEGACY_RANGE_BLOCK=all git push origin main >"$WS/p24" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "the same range IS refused with LEGACY_RANGE_BLOCK=all (tier is load-bearing)" \
    || bad "LEGACY_RANGE_BLOCK=all did not refuse — §9b proves nothing"
git push -q origin main >"$WS/p25" 2>&1
chk "  and passes again under the default (precise)" $? 0
R4="$(git rev-parse HEAD)"

echo "== 10: the class scan FAILS CLOSED when it cannot be trusted =="
# A scan that matches nothing while appearing to run is worse than no scan.
# The probes run against a SCRATCH COPY of the catalogue through
# $CRED_PATTERNS_FILE (t_65604182, review finding 9). The old form moved the
# FLEET catalogue aside and restored it from a script-level EXIT trap: a run that
# was killed in between (SIGKILL cannot be trapped) left every user on the host
# with the class scan refusing their commits until someone noticed. A probe must
# not be able to break the deployed gate.
cp -p "$CATALOGUE" "$WS/cat.scratch"
MISSING="$WS/cat.missing"; rm -f "$MISSING"   # a path that does not exist == unreadable
cp "$WS/clean.txt" fc2.txt && git add fc2.txt
CRED_PATTERNS_FILE="$MISSING" git commit -q -m "commit while the catalogue is missing" >"$WS/c21" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "pre-commit refuses while the catalogue is unreadable (rc=$RC)" || bad "commit allowed with no catalogue"
grep -q 'class-pattern scan unusable' "$WS/c21" && ok "  refusal says the scan is unusable" || bad "  wrong refusal message"
CRED_PATTERNS_FILE="$MISSING" git push origin main >"$WS/p26" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "pre-push refuses while the catalogue is unreadable (rc=$RC)" || bad "push allowed with no catalogue"
grep -q 'fail-closed' "$WS/p26" && ok "  push refusal says fail-closed" || bad "  push refusal message missing"
cmp -s "$CATALOGUE" "$WS/cat.scratch" && ok "  the deployed catalogue was never touched by the probe" \
    || bad "  the probe modified the deployed catalogue"

printf 'unbalanced( [ pattern\n' >> "$WS/cat.scratch"
CRED_PATTERNS_FILE="$WS/cat.scratch" git commit -q -m "commit while a catalogue pattern is invalid" >"$WS/c22" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "an invalid PCRE in the catalogue refuses the commit (rc=$RC)" || bad "commit allowed with an invalid pattern"
grep -q 'not a valid PCRE' "$WS/c22" && ok "  refusal names the invalid pattern (no pattern text is a secret)" || bad "  wrong refusal message"
cmp -s "$CATALOGUE" "$WS/cat.scratch" && bad "  the offending copy is the deployed catalogue" \
    || ok "  only the scratch copy carried the invalid pattern"
git reset -q -- fc2.txt && rm -f fc2.txt

echo "== 11: LEGACY_RANGE_BLOCK=none is report-only; GATE 1 is untouched =="
printf 'aws_access_key_id = "%s"\n' "$AKIA3" > cls3.txt
git add cls3.txt && git commit -q --no-verify -m "L11 class-shaped value through the report-only pass"
HERMES_LEGACY_RANGE_BLOCK=none git push origin main >"$WS/p27" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "with =none the class pass reports and does not block (rc=0)" \
    || { bad "=none still blocked (rc=$RC)"; sed -n 1,10p "$WS/p27" | sed 's/^/      /'; }
grep -q 'ADVISORY in push range' "$WS/p27" && ok "  the downgrade is announced in the output" || bad "  downgrade is silent"
grep -qF "$AKIA3" "$WS/p27" && bad "  value leaked in report-only output" || ok "  report-only output is still fingerprint-only"
R5="$(git rev-parse HEAD)"

cp "$WS/n_api.txt" needle.txt && git add needle.txt
git commit -q --no-verify -m "L12 retired literal under the same knob"
HERMES_LEGACY_RANGE_BLOCK=none git push origin main >"$WS/p28" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "=none does NOT weaken the retired-literal gate (rc=$RC)" || bad "the knob weakened GATE 1"
grep -q 'CRED-GATE' "$WS/p28" && ok "  refusal names CRED-GATE" || bad "  wrong gate fired"
[ "$(git --git-dir="$WS/remote2.git" rev-parse main)" = "$R5" ] \
    && ok "  remote still at R5 (nothing published)" || bad "  remote advanced"
git reset -q --hard "$R5"

echo "== 12: the allowlist is loaded WHOLE (locale collation must not drop entries) =="
# Plain `sort -u` dedupes by the LOCALE's collation, which treats strings that
# differ only in punctuation as equal: on this host it silently dropped real
# entries, so a line the operator had allowlisted was reported anyway (measured on
# the t_0d27779f push itself — the scanner's own quoted rule text). pre-push now
# uses LC_ALL=C like pre-commit. Asserted as a property, so it holds in any locale:
# every raw entry must survive into the effective list the hook builds.
AL="$HOOKS/secret-allowlist.txt"
if [ -r "$AL" ]; then
    missing="$(python3 - "$AL" <<'PY'
import re, subprocess, sys
path = sys.argv[1]
raw = [l.rstrip('\n') for l in open(path, encoding='utf-8', errors='replace')
       if l.strip() and not l.startswith('#')]
eff = subprocess.run(["bash", "-c",
                      "grep -v '^#' \"$1\" | grep -v '^$' | LC_ALL=C sort -u", "_", path],
                     capture_output=True, text=True).stdout.splitlines()
missing = [e for e in raw if e not in eff]
print(len(missing))
for m in missing[:3]:
    print("      dropped entry (first 24 chars): %r" % m[:24], file=sys.stderr)
sys.exit(0)
PY
)"
    [ "${missing:-1}" = 0 ] && ok "every allowlist entry survives into the effective list" \
        || bad "$missing allowlist entr(ies) were dropped while loading"
else
    printf 'INFO  no allowlist at %s\n' "$AL"
fi

# 12b: behaviour — a line quoting the fleet scanner's own rule text must be
# SUPPRESSED, not reported. The shape is assembled at runtime so this harness does
# not carry the very text the catalogue matches (that would only ever pass because
# of the allowlist it is testing).
# The rule text is split across TWO lines on purpose (t_0d27779f): assembled on
# one line it is itself a match for the rule it tests (`BEGIN.*PRIVATE KEY` spans
# the whole line), and the harness then quotes the fleet scanner's rule text in a
# file the scanner reads — the gate refuses this test file for being exactly what
# the test asserts. Splitting keeps the runtime-assembled property and leaves the
# gate armed for anything else in the file.
RULEQ="BEGIN"; RULEM='.*'
RULET="PRIVATE KEY"
RULE="${RULEQ}${RULEM}${RULET}"
if grep -qxF "$RULE" "$AL" 2>/dev/null; then
    printf 'quoting the fleet scanner rule text: %s\n' "$RULE" > quote.txt
    git add quote.txt && git commit -q -m "L13 docs quoting a scanner rule" >"$WS/c23" 2>&1
    chk "  pre-commit suppresses an allowlisted shape too" $? 0
    git push origin main >"$WS/p29" 2>&1
    RC=$?
    [ "$RC" -eq 0 ] && ok "  an allowlisted shape in a pushed range does not block (rc=0)" \
        || { bad "  the allowlisted shape was reported anyway (rc=$RC)"; sed -n 1,8p "$WS/p29" | sed 's/^/      /'; }
    grep -q 'SECRET-CLASS' "$WS/p29" && bad "  the allowlisted entry was ignored by the range pass" \
        || ok "  the range pass honoured the allowlist"
    R6="$(git rev-parse HEAD)"
else
    printf 'INFO  allowlist has no entry for the scanner rule text — 12b skipped\n'
    R6="$(git rev-parse HEAD)"
fi

echo "== 13: a NEW remote ref judges only the commits the push INTRODUCES =="
# A branch cut from master used to re-scan its last 50 commits, i.e. commits that
# are ALREADY PUBLISHED on the remote — public values that can only refuse a
# legitimate push. The range is now the commits the push introduces, whenever the
# remote-tracking refs say what the remote already has.
D="$WS/ns13"; rm -rf "$D"; mkdir -p "$D"
git init -q --bare "$D/up.git"
git init -q -b main "$D/work" >/dev/null 2>&1
cd "$D/work" || exit 2
git config user.name ns13; git config user.email ns13@localhost
git remote add origin "$D/up.git"
printf 'aws_access_key_id = "%s"\n' "$AKIA" > pub.txt
git add pub.txt && git commit -q --no-verify -m "published: a class-shaped line"
git push -q --no-verify origin main
PUB="$(git rev-parse HEAD)"
git update-ref refs/remotes/origin/main "$PUB"

git checkout -q -b feature
cp "$WS/clean.txt" clean.txt && git add clean.txt
git commit -q -m "feature: clean commit" >/dev/null 2>&1
git push origin feature >"$WS/p30" 2>&1
RC=$?
[ "$RC" -eq 0 ] && ok "a NEW branch off published history pushes (rc=0)" \
    || { bad "a legitimate new branch was refused (rc=$RC)"; sed -n 1,10p "$WS/p30" | sed 's/^/      /'; }
grep -q 'SECRET-CLASS' "$WS/p30" && bad "  an already-published commit was re-judged" \
    || ok "  no finding came from the published commit"
# anti-vacuity: the narrowed range still catches a genuine introduction
git checkout -q -b feature2 main
printf 'aws_access_key_id = "%s"\n' "$AKIA2" > cls13.txt
git add cls13.txt && git commit -q --no-verify -m "feature2: introduces a class-shaped credential"
git push origin feature2 >"$WS/p31" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "the narrowed range still REFUSES a real introduction (rc=$RC)" \
    || bad "a genuinely introduced class-shaped value was allowed"
grep -q 'SECRET-CLASS' "$WS/p31" && ok "  and it is attributed to the class scan" || bad "  wrong refusal path"
grep -qF "$AKIA2" "$WS/p31" && bad "  the introduced value leaked into the refusal" \
    || ok "  the introduced value is withheld (fingerprint only)"
cd "$WS" || exit 2

echo "== 14: the repo's own hook copy has NOT drifted from the gate it chains =="
# A repo that vendors a copy of the fleet hooks (hermes-orchestration ships
# .githooks/) gets that copy EXECUTED ON TOP of the fleet hook, because the fleet
# pre-push chains the repository's own hook (GATE 4). A copy that has drifted
# behind the fleet revision therefore re-imposes the old behaviour on every push
# — measured live 2026-09-23: the vendored copy printed the matched line verbatim
# and judged `<sha>~50..<sha>` instead of the range the push introduces, refusing
# a legitimate push and reproducing retired values in the refusal (t_0d27779f).
# The copy itself is legitimate (standalone fallback for hosts without the fleet
# gate), so the property to assert is that a copy which is REACHABLE is the gate
# it copies. Two surfaces, in order of what can actually bite:
#   (a) the INSTALLED repo hook (git's hooks dir, resolved through
#       --git-common-dir because `.git` is a FILE in a linked worktree): it must
#       resolve to the fleet gate, or to a file byte-identical to hooks/<hook>.
#       A stale one is the live defect — it is chained on EVERY push.
#   (b) the vendored .githooks/<hook> copy: byte-equality with hooks/<hook> when
#       it is the installed surface (the fleet-less host that depends on it).
#       When the fleet gate is what is installed the copy is dormant, so drift
#       there is reported as a note rather than a failure — it cannot re-impose
#       anything, and #(a) already fails if it ever becomes reachable.
ROOT="$(cd "$HERE/../../.." 2>/dev/null && pwd)"
FLEETG="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
if [ -n "${ROOT:-}" ] && [ -d "$ROOT/.githooks" ]; then
    COMMON="$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || echo)"
    case "$COMMON" in
        /*) ;;
        ?*) COMMON="$ROOT/$COMMON" ;;
    esac
    INSTALLED_ON_FLEET=no
    for h in pre-commit pre-push; do
        if [ -n "${COMMON:-}" ] && [ -e "$COMMON/hooks/$h" ]; then
            RF="$(readlink -f "$COMMON/hooks/$h" 2>/dev/null || echo)"
            if [ -n "$RF" ] && [ "$RF" = "$(readlink -f "$FLEETG/$h" 2>/dev/null || echo x)" ]; then
                ok "  installed $h resolves to the fleet gate (nothing stale is chained)"
                INSTALLED_ON_FLEET=yes
            elif [ -n "$RF" ] && cmp -s "$RF" "$HERE/../hooks/$h"; then
                ok "  installed $h resolves to a copy byte-identical to hooks/$h"
            else
                bad "  installed $h resolves to a STALE copy (${RF:-<unresolvable>}) — GATE 4 chains it on every push"
            fi
        fi
    done
    for h in pre-commit pre-push; do
        if [ -f "$ROOT/.githooks/$h" ] && cmp -s "$ROOT/.githooks/$h" "$HERE/../hooks/$h"; then
            ok "  .githooks/$h is byte-identical to the versioned hooks/$h"
        elif [ "$INSTALLED_ON_FLEET" = yes ]; then
            printf 'NOTE  .githooks/%s differs from hooks/%s but is dormant (the fleet gate is installed)\n' "$h" "$h"
        else
            bad "  .githooks/$h has drifted from the versioned hooks/$h"
        fi
    done
    if [ -x "$ROOT/scripts/install-hooks.sh" ]; then
        grep -q 'GIT_HOOKS_DIR' "$ROOT/scripts/install-hooks.sh" \
            && ok "  install-hooks.sh prefers the fleet gate when it is installed" \
            || bad "  install-hooks.sh does not prefer the fleet gate"
        grep -q -- '--git-common-dir' "$ROOT/scripts/install-hooks.sh" \
            && ok "  install-hooks.sh resolves the hooks dir through git (worktree-safe)" \
            || bad "  install-hooks.sh uses a literal \$REPO/.git/hooks path (silently inert in a worktree)"
    fi
else
    printf 'INFO  no vendored hooks at %s/.githooks — section skipped\n' "${ROOT:-<unknown>}"
fi

echo "== 15: a finding that cannot be fingerprinted refuses the hook (t_65604182) =="
# The report IS the sha256/12 fingerprint — the matched value is never printed.
# If `sha256sum` is missing or fails, the digest came back EMPTY, the hook printed
# `sha256/12=` with nothing after it, and the scan carried on: a report that names
# a finding without fingerprinting it, i.e. the fingerprint-only contract
# degrading silently. Both hooks must refuse and say why.
#
# The stub is SELECTIVE on purpose. The literal gate also hashes — but only the
# needle table (tab-separated rows), never a single-line value — so a wholly
# broken `sha256sum` is caught by the literal gate first and the assertion below
# would be testing the wrong gate. The control commit asserts the stub really is
# selective; §15b/§15c then assert the class scan refuses, on both hooks.
FP15="AKIA""W9QK2ZVJ4RNB7XTP"      # synthetic, pattern-shaped, not a key
if grep -qF -e "$FP15" "$HOOKS/secret-allowlist.txt" 2>/dev/null; then
    bad "15 fixture is allowlisted — the fingerprint assertions would be vacuous"
fi
REAL_SHA="$(command -v sha256sum)"
REAL_GIT="$(command -v git)"
D="$WS/ns15"; rm -rf "$D"; mkdir -p "$D"
git init -q --bare "$D/up.git"
git init -q -b main "$D/work" >/dev/null 2>&1
cd "$D/work" || exit 2
git config user.name ns15; git config user.email ns15@localhost
git remote add origin "$D/up.git"
cp "$WS/clean.txt" clean.txt && git add clean.txt && git commit -q -m "ns15 baseline"
git push -q origin main >"$WS/p32" 2>&1
chk "15 setup: clean baseline push" $? 0
R15="$(git rev-parse HEAD)"

# a `sha256sum` that fails for the class scan's digests and works for the table
STUB="$D/nofp"; mkdir -p "$STUB"
cat > "$STUB/sha256sum" <<STUBEOF
#!/bin/sh
tmp="\$(mktemp)"
cat > "\$tmp"
# tab-separated input == the literal gate's needle table: behave normally
if grep -q "$(printf '\t')" "\$tmp"; then exec $REAL_SHA "\$tmp"; fi
exit 3
STUBEOF
chmod +x "$STUB/sha256sum"

# The facility is checked UP-FRONT, in the same fail-closed posture as an
# unreadable catalogue: while the digest is unusable even a CLEAN commit is
# refused, because the scan cannot report a finding it cannot fingerprint.
# (A "clean commit still lands with the stub in PATH" control would be wrong:
# it would assert the opposite of the fail-closed property.)
cp "$WS/clean.txt" ctl.txt && git add ctl.txt
PATH="$STUB:$PATH" git commit -q -m "15 control: clean content with an unusable digest" >"$WS/c30" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "control: even a CLEAN commit is refused while the digest is unusable (rc=$RC)" \
    || bad "control: a clean commit was ALLOWED with an unusable sha256sum (the facility check is not load-bearing)"
grep -q 'fingerprinted' "$WS/c30" && ok "  the control refusal names the fingerprint facility" \
    || bad "  the control refusal does not name the facility"
git reset -q -- ctl.txt && rm -f ctl.txt

# 15a: pre-commit, digest computation fails
printf 'aws_access_key_id = "%s"\n' "$FP15" > fp15.txt
git add fp15.txt
PATH="$STUB:$PATH" git commit -q -m "15a: a class-shaped value with no usable digest" >"$WS/c31" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "pre-commit REFUSES when a finding cannot be fingerprinted (rc=$RC)" \
    || bad "pre-commit allowed the commit with an unusable digest"
grep -q 'fingerprinted' "$WS/c31" && ok "  refusal says the finding cannot be fingerprinted" \
    || bad "  no fingerprint-facility refusal (the digest degraded silently)"
fp_shape=0; fp_n=0
while IFS= read -r tok; do
    fpd="${tok#sha256/12=}"
    fp_n=$((fp_n+1))
    [ "${#fpd}" -eq 12 ] || fp_shape=1
    case "$fpd" in *[!0-9a-f]*) fp_shape=1 ;; esac
done < <(grep -o 'sha256/12=[^ ]*' "$WS/c31" 2>/dev/null)
[ "$fp_shape" -eq 0 ] && ok "  no empty/malformed fingerprint in the refusal (digests printed: $fp_n)" \
    || bad "  a finding was reported with an unusable fingerprint"
grep -qF "$FP15" "$WS/c31" && bad "  the value leaked into the refusal" || ok "  no value in the refusal"
git reset -q --hard "$R15" && git clean -qfd

# 15b: pre-push, digest computation fails
printf 'aws_access_key_id = "%s"\n' "$FP15" > fp15p.txt
git add fp15p.txt && git commit -q --no-verify -m "15b: introduce a class-shaped value in the range"
PATH="$STUB:$PATH" git push origin main >"$WS/p33" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "pre-push REFUSES when a finding cannot be fingerprinted (rc=$RC)" \
    || bad "pre-push allowed the push with an unusable digest"
grep -q 'fingerprinted' "$WS/p33" && ok "  push refusal says the finding cannot be fingerprinted" \
    || bad "  no fingerprint-facility refusal on the push path"
fp_shape=0; fp_n=0
while IFS= read -r tok; do
    fpd="${tok#sha256/12=}"
    fp_n=$((fp_n+1))
    [ "${#fpd}" -eq 12 ] || fp_shape=1
    case "$fpd" in *[!0-9a-f]*) fp_shape=1 ;; esac
done < <(grep -o 'sha256/12=[^ ]*' "$WS/p33" 2>/dev/null)
[ "$fp_shape" -eq 0 ] && ok "  no empty/malformed fingerprint in the push refusal (digests printed: $fp_n)" \
    || bad "  a push finding was reported with an unusable fingerprint"
grep -qF "$FP15" "$WS/p33" && bad "  the value leaked into the push refusal" || ok "  no value in the push refusal"
git reset -q --hard "$R15" && git clean -qfd

# 15c: a digest that is not a digest (12 chars, not hex) must not pass as one
STUB2="$D/shapefp"; mkdir -p "$STUB2"
cat > "$STUB2/sha256sum" <<STUBEOF
#!/bin/sh
tmp="\$(mktemp)"
cat > "\$tmp"
if grep -q "$(printf '\t')" "\$tmp"; then exec $REAL_SHA "\$tmp"; fi
printf 'notadigestxx\n'
STUBEOF
chmod +x "$STUB2/sha256sum"
printf 'aws_access_key_id = "%s"\n' "$FP15" > fp15b.txt
git add fp15b.txt
PATH="$STUB2:$PATH" git commit -q -m "15c: a class-shaped value with a malformed digest" >"$WS/c32" 2>&1
RC=$?
[ "$RC" -ne 0 ] && ok "pre-commit REFUSES when the digest is not 12 hex chars (rc=$RC)" \
    || bad "pre-commit accepted a malformed digest as a fingerprint"
grep -q 'fingerprinted' "$WS/c32" && ok "  refusal names the unusable fingerprint facility" \
    || bad "  a malformed digest was reported as if it were a fingerprint"
git reset -q --hard "$R15" && git clean -qfd
cd "$WS" || exit 2

echo "== 16: the class-scan temp file never survives the hook (t_65604182) =="
# ADDED_FILE holds the ADDED LINE TEXT of a pushed range — verbatim, so it can
# carry a value the class scan has just matched. It was removed on the normal path
# only: a signal mid-scan left that text on disk after the hook returned (mode
# 600, but still a credential persisting past the hook). The cleanup trap now
# covers every exit, and this asserts it on a KILLED run — plus a control that the
# cleanup did not break the happy path.
D="$WS/ns16"; rm -rf "$D"; mkdir -p "$D"
git init -q --bare "$D/up.git"
git init -q -b main "$D/work" >/dev/null 2>&1
cd "$D/work" || exit 2
git config user.name ns16; git config user.email ns16@localhost
git remote add origin "$D/up.git"
cp "$WS/clean.txt" clean.txt && git add clean.txt && git commit -q -m "ns16 baseline"
git push -q origin main >"$WS/p34" 2>&1
chk "16 setup: clean baseline push" $? 0

# The kill is delivered by a WATCHER that waits for the class-scan temp file to
# appear and only then signals the hook. No fake `git` in PATH: git runs hooks
# with a scrubbed PATH, so a stub `git` is never reached from inside the hook
# (measured — the stub logged only git's own argv, never the hook's calls).
KDIR="$D/tmp"; mkdir -p "$KDIR"
cp "$WS/clean.txt" k16.txt && git add k16.txt && git commit -q -m "16: a clean commit whose range the class scan judges"
TMPDIR="$KDIR" git push origin main >"$WS/p35" 2>&1 &
PUSH_PID=$!
for _ in $(seq 1 600); do
    if ls "$KDIR"/fleet-added-lines.* >/dev/null 2>&1; then
        _hp="$(pgrep -f "$HOOKS/pre-push" | head -1)"
        if [ -n "$_hp" ]; then kill -TERM "$_hp" 2>/dev/null && : > "$D/killmark" && break; fi
    fi
    sleep 0.01
done
wait "$PUSH_PID"
RC=$?
[ -f "$D/killmark" ] && ok "  the hook was killed while extracting the range (the fixture is not vacuous)" \
    || bad "  the kill never fired — the assertion below would prove nothing"
[ "$RC" -ne 0 ] && ok "  the killed push did not publish anything (rc=$RC)" || bad "  the push succeeded despite the kill"
leftover="$(ls -A "$KDIR" 2>/dev/null | grep '^fleet-' | tr '\n' ' ')"
[ -z "$leftover" ] && ok "  no temp artefact survived the killed run (ADDED_FILE and REFS_FILE)" \
    || bad "  temp artefacts survived the killed run: $leftover"

cp "$WS/clean.txt" k17.txt && git add k17.txt && git commit -q -m "16: a second clean commit, pushed normally"
TMPDIR="$KDIR" git push origin main >"$WS/p36" 2>&1
chk "  control: the normal path still pushes (cleanup does not break the hook)" $? 0
leftover="$(ls -A "$KDIR" 2>/dev/null | grep '^fleet-' | tr '\n' ' ')"
[ -z "$leftover" ] && ok "  no temp artefact after the normal path either" \
    || bad "  temp artefacts survived the normal path: $leftover"
cd "$WS" || exit 2

# ---------------------------------------------------------------- 17: hook cost
echo "== 17: hook cost — O(files), not O(files x patterns) (hookperf.sh) =="
# The 2026-10-08 pathology: pre-commit ran (N_patterns x N_files) greps and a
# 100+-file merge commit exceeded 9 minutes. hookperf.sh is hermetic (no live
# needles) and fails if that cost returns.
if bash "$HERE/hookperf.sh" >"$WS/hookperf.out" 2>&1; then
    ok "  hookperf: single-pass hooks stay within the time and subprocess budgets"
else
    bad "  hookperf FAILED — the O(patterns x files) hook cost is back"
    sed -n 1,25p "$WS/hookperf.out" | sed 's/^/      /'
fi

echo ""
echo "== summary: $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
