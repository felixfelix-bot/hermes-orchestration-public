#!/usr/bin/env bash
# test-litscan.sh — prove PASS 2 (literal gate) of the nightly scanner works:
#   * a literal in an UNTRACKED working-tree file is reported
#   * a literal in a COMMITTED tree whose working tree was scrubbed is reported
#   * a clean repo is not reported
#   * the report never prints a literal value
#   * CRED-H3c: a `.git` DIRECTORY that git rejects is NOT a repo (the live
#     /home/fleet/.git shape), the skip is reported, a 0-commit repo still IS
#     scanned, and a PASS 1 killed by the per-repo cap is reported as
#     `truncated-p1` / INCOMPLETE instead of passing as a clean repo
# Uses a HOME_DIR-substituted copy of the real scanner (only that line differs)
# and a fixture home under /tmp (a /worktrees/ path would be skipped by SKIP_DIRS).
set -uo pipefail
WS="${CRED_LITSCAN_WS:-$(mktemp -d "${TMPDIR:-/tmp}/cred-litscan.XXXXXX")}"
# The scanner under test is the one SHIPPED NEXT TO this harness: the revision
# under test must be the file that is exercised. (Testing a hardcoded live path
# meant this harness silently graded the shared working tree instead -- it green-lit
# a scanner it never ran, and went red the moment that tree held a different
# revision.) Override with CRED_LITSCAN_SRC=<path> to grade another revision.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="${CRED_LITSCAN_SRC:-$HERE/../../scan_all_repos_for_secrets.sh}"
if [ ! -f "$SRC" ]; then
    # harness copied out of its tree: fall back to the deployed nightly scanner
    SRC=/home/fleet/.hermes/scripts/scan_all_repos_for_secrets.sh
fi
# The fixture home MUST live under /tmp (a /worktrees/ path would be skipped by
# SKIP_DIRS, and $TMPDIR on this fleet is $HOME/.tmp). It is UNIQUE PER RUN:
# a fixed path made two concurrent harness runs share one fixture home — the
# second `rm -rf`s and re-populates it under the first, which then reports
# entries the other run created (observed 2026-09-23: one of two parallel runs
# collapsed to 9 passed / 28 failed, and the loser's report attributed a
# finding to a repo it had just seen being recreated). Nothing outside this
# harness may depend on the fixture path.
FIX="$(mktemp -d /tmp/litscan-fixture.XXXXXX)"
PASS=0; FAIL=0
ok()  { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }
chk() { if [ "$2" = "$3" ]; then ok "$1 (rc=$2)"; else bad "$1 (want $3, got $2)"; fi; }

# t_65604182 (review finding 10): the hooks dir is a knob, so the scanner can be
# proven against a revision BEFORE it is deployed (GIT_HOOKS_DIR=<staged set>),
# and this stops being a hardcoded /home/<user> path on other fleet hosts.
HOOKS="${GIT_HOOKS_DIR:-$HOME/.git-hooks}"
mkdir -p "$FIX/home/.git-hooks"
ln -s "$HOOKS/cred_gate.sh"         "$FIX/home/.git-hooks/cred_gate.sh"
ln -s "$HOOKS/cred-needles.txt"     "$FIX/home/.git-hooks/cred-needles.txt"
ln -s "$HOOKS/build-cred-needles.py" "$FIX/home/.git-hooks/build-cred-needles.py"
ln -s "$HOOKS/redact-needles.py"    "$FIX/home/.git-hooks/redact-needles.py"

python3 - "$FIX/home" <<'PY'
import os, subprocess, sys
home = sys.argv[1]
lit = None
for line in open(home + '/.git-hooks/cred-needles.txt'):
    if line.startswith('#') or not line.strip():
        continue
    rid, val = line.rstrip('\n').split('\t', 1)
    if rid == 'masterpwd':
        lit = val
assert lit, 'masterpwd rule missing'
cls = None           # a value that ALSO matches a class pattern (PASS 1 fires)
for line in open(home + '/.git-hooks/cred-needles.txt'):
    if line.startswith('#') or not line.strip():
        continue
    _rid, _val = line.rstrip('\n').split('\t', 1)
    if _val.startswith('nsec1') or _val.startswith('sk-'):
        cls = _val
        break
G = ['git', '-c', 'user.name=fix', '-c', 'user.email=fix@localhost']
def repo(name):
    d = os.path.join(home, name)
    os.makedirs(d)
    subprocess.run(['git', 'init', '-q', '-b', 'master', d], check=True)
    subprocess.run(['git', 'config', '--local', 'core.hooksPath', os.path.join(d, '.no-hooks')], cwd=d, check=True)
    return d
# 1) literal in an untracked working-tree file
d = repo('dirty_worktree')
open(os.path.join(d, 'residue.txt'), 'w').write(f'SUDO_PASSWORD="{lit}"\n')
# 2) literal committed, then scrubbed in the working tree (the re-publish shape)
d = repo('dirty_commit')
open(os.path.join(d, 'payload.txt'), 'w').write(f'vault master: {lit}\n')
subprocess.run(G + ['add', 'payload.txt'], cwd=d, check=True)
subprocess.run(G + ['commit', '-q', '--no-verify', '-m', 'carries literal'], cwd=d, check=True)
open(os.path.join(d, 'payload.txt'), 'w').write('vault master: RETRIEVE_FROM_VAULT\n')
# 2b) class-shaped literal (nsec1…/sk-…): PASS 1 greps it and used to paste the
#     raw matching line into the report.  Only reachable when the table has one.
if cls:
    d = repo('class_leak')
    open(os.path.join(d, 'key.txt'), 'w').write('k=%s\n' % cls)
# 2c) class-SHAPED values that are NOT in the needle table.  The presentation
#     layer only knew the 30 retired literals, so a live scan (2026-09-18)
#     pasted other repos' fixtures and doc placeholders verbatim:
#     `"nsec_hex": "0000…0001"`, `Bearer sk-xxxx…`, `npub_to_x_only("nsec1vrk…")`.
#     Built programmatically so this test file never contains a
#     credential-shaped literal of its own.
shapes = {
    'nsec1': 'nsec1' + 'y' * 58,
    'sk': 'sk-' + 'z' * 20,
    'hex64': '1' * 64,
}
d = repo('class_shape')
open(os.path.join(d, 'a.txt'), 'w').write('nsec = %s\n' % shapes['nsec1'])
open(os.path.join(d, 'b.txt'), 'w').write('Authorization: "Bearer %s"\n' % shapes['sk'])
open(os.path.join(d, 'c.json'), 'w').write('{"nsec_hex": "%s"}\n' % shapes['hex64'])
with open(os.path.join(home, 'class-shapes.list'), 'w') as fh:
    for _v in shapes.values():
        fh.write(_v + '\n')

# 3) clean repo
d = repo('clean_repo')
open(os.path.join(d, 'readme.txt'), 'w').write('nothing sensitive here\n')

# 4) a .git DIRECTORY that is not a repository — the exact live shape of
#    /home/fleet/.git (renamed .git.stray-2026-09-18): a directory holding only
#    hooks/.  Discovery used to derive the repo as `dirname`, so this made the
#    WHOLE fixture home the scanner's entry #1 (and on the live fleet it cost 224s
#    of the sweep before any real repo was reached).  Created LAST so the `git
#    init` calls above never see it.
os.makedirs(os.path.join(home, '.git', 'hooks'), exist_ok=True)
open(os.path.join(home, '.git', 'hooks', 'pre-push'), 'w').write('#!/bin/sh\n# stray\n')

# 5) a real repo with NO commits: `git rev-parse --git-dir` accepts it (a HEAD
#    check would not), and its working-tree residue must still be scanned — the
#    regression guard against validating discovery too strictly.
d = repo('empty_repo')
open(os.path.join(d, 'notes.txt'), 'w').write('no commits yet\n')

# 6) the entry for scenario B (per-repo cap): its PASS 1 is made slow by the
#    `grep` test double, which also emits a synthetic class-shaped match so the
#    harness can prove that PARTIAL output is kept and attributed.
d = repo('slow_p1')
open(os.path.join(d, 'slow_p1.txt'), 'w').write('plain file\n')

# 7) residue in $HOME that belongs to NO repo: invisible to every repo pass, and
#    the reason SCAN_HOME_SWEEP (scenario C) exists.  Same shape as the live
#    ~/secrets/node-b-fleet-login-2026-09-16.txt note found on 2026-09-18.
open(os.path.join(home, 'top-level-residue.txt'), 'w').write('login note: %s\n' % lit)

# 8) a DAMAGED .git that is NOT an ancestor of other entries (the live fleet has
#    30: a mutilated .git with no HEAD, e.g. ~/repos/coinos).  Its working tree
#    must still be scanned — dropping it would remove coverage the pre-fix scanner
#    had.  The residue here is class-SHAPED but not in the needle table, so it does
#    not move the literal-gate tally the other assertions pin.
d = os.path.join(home, 'damaged_git')
os.makedirs(os.path.join(d, '.git', 'hooks'))
open(os.path.join(d, 'leftover.txt'), 'w').write('leftover key=%s\n' % ('sk-' + 'z' * 20))
print('fixture home ready')
PY

# HOME_DIR-substituted copy of the real scanner
sed "s|^HOME_DIR=\"/home/fleet\"|HOME_DIR=\"$FIX/home\"|" "$SRC" > "$WS/litscan.fixture.sh"
diff <(grep -v '^HOME_DIR=' "$SRC") <(grep -v '^HOME_DIR=' "$WS/litscan.fixture.sh") >/dev/null \
    && ok "fixture scanner is byte-identical to the real one except HOME_DIR" \
    || bad "fixture copy differs beyond HOME_DIR"
chmod +x "$WS/litscan.fixture.sh"

# The harness must not clobber the production report path (it did before): the
# report location is now a scanner knob, so the fixture writes its own.
PROD_REP=/tmp/secret-scan-report.md
PRE_MD5=$(md5sum "$PROD_REP" 2>/dev/null | awk '{print $1}'); PRE_MD5=${PRE_MD5:-none}
SECRET_SCAN_REPORT="$WS/scan-report.md" "$WS/litscan.fixture.sh" --report-only >"$FIX/run.out" 2>&1
RC=$?
REP="$WS/scan-report.md"
[ -f "$REP" ] && ok "report written ($REP)" || bad "no report written"

grep -q 'dirty_worktree' "$REP" && ok "untracked working-tree literal reported" || bad "working-tree literal missed"
grep -q 'committed file at HEAD' "$REP" && ok "committed-HEAD literal reported (re-publish shape)" || bad "committed-tree literal missed"
grep -q 'dirty_commit' "$REP" && ok "  finding attributed to the right repo" || bad "  wrong/no attribution"
# A clean repo must not be a FINDING. This check is anchored on the finding
# SECTION HEADER (`### <name> — retired credential literal`, `### <name> (N hits)`),
# not on a bare name match: `## Timings` legitimately lists entry names — paths,
# including clean repos — so the old `grep -q clean_repo` also fired when a clean
# fixture repo merely landed in the slowest-5 table. That is the flake that made
# two concurrent harness runs report different verdicts on 2026-09-23. The
# pattern's sensitivity is proven by the positive control right above it.
grep -qE '^### dirty_worktree — retired credential literal' "$REP" \
    && ok "finding-section pattern is sensitive (positive control)" \
    || bad "finding-section pattern misses a real finding (negative check would be vacuous)"
grep -qE '^### clean_repo( |$)' "$REP" && bad "clean repo wrongly reported as a finding" || ok "clean repo not reported as a finding"
grep -q 'literal-gate: 3' "$REP" && ok "violation tally counts all three literal findings" || bad "wrong literal tally: $(grep 'Violations found' "$REP")"
[ "$RC" -ne 0 ] && ok "exit code non-zero when literals are present (rc=$RC)" || bad "exit 0 despite literals"
grep -q 'class_leak' "$REP" && ok "class-pattern hit reported" || bad "class-pattern hit missed"
grep -q '^\[1/' "$FIX/run.out" && ok "progress lines emitted (liveness)" || bad "no progress output"
[ -e "$FIX/home/.tmp/secret-scan.lock" ] && ok "single-instance lock taken" || bad "no lock file"
POST_MD5=$(md5sum "$PROD_REP" 2>/dev/null | awk '{print $1}'); POST_MD5=${POST_MD5:-none}
[ "$PRE_MD5" = "$POST_MD5" ] && ok "fixture run did not clobber the production report" || bad "production report was overwritten"

# 2c) the presentation layer must mask class-SHAPED values it did NOT get from
#     the needle table as well: the report is a leak channel for those too (they
#     are other repos' fixtures / doc placeholders, still credential material).
VLEAK=0
while IFS= read -r v; do
    [ -n "$v" ] || continue
    if grep -qF -- "$v" "$REP"; then
        bad "class-shaped (non-needle) value leaked into the report"
        VLEAK=1
    fi
done < "$FIX/home/class-shapes.list"
[ "$VLEAK" -eq 0 ] && ok "class-shaped (non-needle) values masked in the report"
grep -q 'class_shape' "$REP" && ok "class-shape repo still attributed in the report" || bad "class-shape repo missing from report"
grep -q 'redacted class=' "$REP" && ok "class redaction marker present in the report" || bad "no class redaction marker"

# --- CRED-H3c: discovery validation + honest truncation reporting -------------
grep -q "not-a-repo .*$FIX/home\$" "$FIX/run.out" \
    && ok "malformed .git (a dir git does not accept) reported as not-a-repo" \
    || bad "malformed .git not reported as not-a-repo"
if grep -qE "^\[[0-9]+/[0-9]+\] $FIX/home\$" "$FIX/run.out"; then
    bad "the whole home directory is still scanned as a repo"
else
    ok "the whole home directory is no longer scanned as a repo"
fi
grep -q '### Not a repository' "$REP" \
    && ok "not-a-repo skip surfaced in the report" \
    || bad "not-a-repo skip missing from the report"
grep -q "^\[[0-9]*/[0-9]*\] $FIX/home/empty_repo\$" "$FIX/run.out" \
    && ok "0-commit repo still scanned (validation is not over-strict)" \
    || bad "0-commit repo was dropped by discovery"
grep -q "damaged-git .*$FIX/home/damaged_git\$" "$FIX/run.out" \
    && ok "damaged .git (not an ancestor) reported as damaged-git" \
    || bad "damaged .git not reported"
grep -q '^\[[0-9]*/[0-9]*\] .*damaged_git$' "$FIX/run.out" && grep -q '### damaged_git (' "$REP" \
    && ok "damaged .git WORKING TREE still scanned (pre-fix coverage preserved)" \
    || bad "damaged .git working tree was dropped from the scan"
grep -q '## Timings' "$REP" && grep -q 'Slowest entries (top 5' "$REP" \
    && ok "per-entry timings reported in the report" \
    || bad "no per-entry timing section in the report"
grep -q 'Whole-home sweep (SCAN_HOME_SWEEP)\*\*: off' "$REP" \
    && ok "whole-home sweep reported as OFF by default (opt-in knob)" \
    || bad "whole-home sweep state not reported"
grep -q '\*\*Coverage\*\*: complete' "$REP" \
    && ok "clean fixture run is not marked INCOMPLETE" \
    || bad "clean fixture run wrongly marked INCOMPLETE: $(grep -- '- \*\*Coverage\*\*' "$REP")"

# --- CRED-H3c scenario B: a PASS 1 killed by the per-repo cap -----------------
# The cap is made deterministic with a `grep` test double that emits one synthetic
# match (a class shape, so it must be redacted) and then blocks until the scanner's
# timeout kills it: no dependence on real grep speed, and only the scanner's PASS 1
# pattern (which carries the literal `(?i)(nsec`) triggers it — cred_gate.sh's own
# greps use other patterns and keep the real binary.
SHIM="$WS/shim"
mkdir -p "$SHIM"
cat > "$SHIM/grep" <<'SH'
#!/usr/bin/env bash
case " $* " in
  *'(?i)(nsec'*)
      printf '%s\n' "slow_p1.txt:1:key=sk-$(printf 'z%.0s' {1..20})"
      sleep "${SHIM_SLEEP:-30}"
      ;;
esac
exec /usr/bin/grep "$@"
SH
chmod +x "$SHIM/grep"

SECRET_SCAN_REPORT="$WS/trunc-report.md" SCAN_FILTER=slow_p1 SCAN_TIMEOUT=1 \
    PATH="$SHIM:$PATH" "$WS/litscan.fixture.sh" >"$FIX/run-trunc.out" 2>&1
RC_TRUNC=$?
TREP="$WS/trunc-report.md"
[ -f "$TREP" ] && ok "truncation run still wrote a report" || bad "no report on the truncated run"
grep -q 'truncated-p1 .*slow_p1' "$FIX/run-trunc.out" \
    && ok "capped PASS 1 surfaced as truncated-p1 on stdout" \
    || bad "capped PASS 1 was not surfaced (silent truncation)"
grep -q 'slow_p1' "$TREP" && grep -q 'Truncated — the per-repo cap' "$TREP" \
    && ok "truncated entry listed under Coverage gaps in the report" \
    || bad "truncated entry missing from the report's coverage gaps"
grep -q '\*\*Coverage\*\*: ⚠️ INCOMPLETE' "$TREP" \
    && ok "truncated run marked INCOMPLETE in the report" \
    || bad "truncated run reported as complete: $(grep -- '- \*\*Coverage\*\*' "$TREP")"
[ "$RC_TRUNC" -ne 0 ] && ok "truncated run exits non-zero (rc=$RC_TRUNC)" || bad "truncated run exited 0"
grep -q 'slow_p1 (1 hits' "$TREP" \
    && ok "partial PASS 1 output kept AND attributed (not discarded, not clean)" \
    || bad "partial PASS 1 output lost"

# --- CRED-H3c scenario C: the opt-in whole-home sweep ------------------------
HREP="$WS/home-report.md"
SECRET_SCAN_REPORT="$HREP" SCAN_HOME_SWEEP=1 "$WS/litscan.fixture.sh" >"$FIX/run-home.out" 2>&1
[ -f "$HREP" ] && ok "home-sweep run wrote a report" || bad "no report from the home-sweep run"
grep -q 'Whole-home sweep: ON' "$FIX/run-home.out" \
    && ok "SCAN_HOME_SWEEP=1 announced on stdout" \
    || bad "SCAN_HOME_SWEEP=1 not announced"
grep -q '### home — retired credential literal' "$HREP" \
    && ok "residue outside every repo IS visible to the home sweep" \
    || bad "home-wide residue not reported: $(grep -c 'retired credential' "$HREP") literal section(s)"
FIRST_P1=$(grep -m1 -E '^\[[0-9]+/[0-9]+\] ' "$FIX/run-home.out")
LAST_P1=$(grep -E '^\[[0-9]+/[0-9]+\] ' "$FIX/run-home.out" | tail -1)
case "$LAST_P1" in
    *"$FIX/home") ok "home sweep entry runs LAST (cannot starve the repo passes)" ;;
    *) bad "home sweep is not the last entry: $LAST_P1" ;;
esac
case "$FIRST_P1" in
    *"$FIX/home") bad "home sweep entry runs FIRST — the 224s starvation shape" ;;
    *) ok "home sweep entry is ordered after the repos" ;;
esac

if grep -qF -f <(grep -v '^#' "$HOOKS/cred-needles.txt" | cut -f2) "$REP" 2>/dev/null; then
    bad "a literal value leaked into the report"
else
    ok "class-pattern excerpt is redacted (no literal in report)"
fi

echo "== leak check =="
if grep -qF -f <(grep -v '^#' "$HOOKS/cred-needles.txt" | cut -f2) "$REP" "$FIX/run.out" 2>/dev/null; then
    bad "a literal value leaked into the report/output"
else
    ok "no literal value in the report or run output"
fi

echo ""
echo "== summary: $PASS passed, $FAIL failed =="
[ "$FAIL" -eq 0 ]
