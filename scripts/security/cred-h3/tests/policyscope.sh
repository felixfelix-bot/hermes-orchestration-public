#!/usr/bin/env bash
# policyscope.sh — the SCOPE of the retired-literal gate's policy (card t_3f2c9f1d).
#
# Four claims, each measured, never asserted from prose:
#   A  EXEMPTION ROWS ARE REPO-SCOPED — a row applies only in the repo it names
#      (matched against the checkout's identity keys: owner/name per remote, the
#      unqualified name, the top-level basename). `*` is the explicit fleet-global
#      opt-in; a legacy 4-field row still loads as fleet-global and warns.
#   B  ADDED-LINE SYMMETRY — the policy never protects an ADDED line, in ANY mode,
#      so commit time refuses exactly what pre-push refuses, inside an exempt path.
#   C  RANGE CHOICE FOR A NEW REF — GATE 1b/GATE 3 judge what the push introduces
#      (remote sha, then `--not --remotes`); the fail-closed `<tip>~N..<tip>` window
#      is used only when the repo has no remote knowledge, and it says so.
#   D  NEEDLE TABLE IS NOT REGENERATED BLIND — a bare run writes a candidate and a
#      masked delta; only --install replaces the live table.
#   E  THE ENFORCED SET IS THE VERSIONED POLICY — an id listed in
#      hooks/cred-needles-exclude.txt is absent from the generated table (and its
#      exclusion is announced); the deployed table is current against THAT policy; an
#      exclusion row naming an unknown id is inert (stricter, never looser).
#
# Hermetic: everything happens in a mktemp -d scratch dir. The needle table is read
# (never written) and no test prints a literal: findings carry ids and fingerprints,
# and the final leak guard greps every captured byte for a needle value.
#
# 0 = every assertion passed, 1 = at least one failed.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOKS="$(cd "$HERE/.." && pwd)/hooks"
GATE="$HOOKS/cred_gate.sh"
TBL="${CRED_GATE_NEEDLES:-$HOME/.git-hooks/cred-needles.txt}"
WS="${CRED_POLICYSCOPE_WS:-$(mktemp -d /tmp/policyscope.XXXXXX)}"
rm -rf "$WS"; mkdir -p "$WS"
mkdir -p "$WS/b" "$WS/d"
LOG="$WS/all.log"; : > "$LOG"
PASS=0; FAIL=0
ok()  { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }

[ -r "$TBL" ] || { echo "needle table unreadable: $TBL" >&2; exit 2; }
# The harness grades the VERSIONED hooks (SELF_DIR = scripts/security/cred-h3/hooks),
# which carry no needle table of their own — the table is host-local operator data, so
# point both the gate engine and the pre-push hook's child calls at the deployed one.
export CRED_GATE_NEEDLES="$TBL"
[ -x "$GATE" ] || { echo "gate not executable: $GATE" >&2; exit 2; }

umask 077
LIT="$WS/needles.values"          # mode 600, never printed, removed with the workspace
python3 - "$TBL" "$LIT" <<'PY'
import sys
tbl, out = sys.argv[1], sys.argv[2]
vals = []
for line in open(tbl):
    if line.startswith("#") or not line.strip():
        continue
    vals.append(line.rstrip("\n").split("\t", 1)[1])
open(out, "w").write("\n".join(vals) + "\n")
PY

mkcarrier() {  # $1=out file  $2=rule id  (the value is never echoed)
    python3 - "$TBL" "$1" "$2" <<'PY'
import sys
tbl, out, rid = sys.argv[1], sys.argv[2], sys.argv[3]
for line in open(tbl):
    if line.startswith("#") or not line.strip():
        continue
    r, v = line.rstrip("\n").split("\t", 1)
    if r == rid:
        open(out, "w").write("SUDO_PASSWORD=%s\n" % v)
        sys.exit(0)
sys.exit("rule not in table: " + rid)
PY
}

export GIT_CONFIG_GLOBAL="$WS/gitconfig"
: > "$GIT_CONFIG_GLOBAL"
git config --file "$GIT_CONFIG_GLOBAL" user.name t
git config --file "$GIT_CONFIG_GLOBAL" user.email t@localhost
git config --file "$GIT_CONFIG_GLOBAL" commit.gpgsign false
git config --file "$GIT_CONFIG_GLOBAL" init.defaultBranch master

mkrepo() {  # $1=dir  $2=remote-url
    mkdir -p "$1"
    ( cd "$1" && git init -q . && git remote add origin "$2" )
    mkdir -p "$1/carrier"
    mkcarrier "$1/carrier/carry.txt" masterpwd
}

R1="$WS/a/repo-x"; mkrepo "$R1" "https://github.com/acme/repo-x.git"
R2="$WS/a/other";  mkrepo "$R2" "https://github.com/beta/other.git"
R3="$WS/a/wt-9";   mkrepo "$R3" "https://github.com/acme/repo-x.git"

row() { printf '%s\tmasterpwd\tcarrier/*.txt\tt_policyscope\t%s\n' "$1" "$2"; }
T_REPOX="$WS/t-repox.txt";   row "repo-x" "scoped to the repo it was written for" > "$T_REPOX"
T_ACME="$WS/t-acme.txt";     row "acme/repo-x" "owner-qualified key"                > "$T_ACME"
T_BETA="$WS/t-beta.txt";     row "beta/repo-x" "a DIFFERENT owner must not match"   > "$T_BETA"
T_WT9="$WS/t-wt9.txt";       row "wt-9" "basename key of the checkout"             > "$T_WT9"
T_STAR="$WS/t-star.txt";     row "*" "explicit fleet-global opt-in"                 > "$T_STAR"
T_LEGACY="$WS/t-legacy.txt";   printf 'masterpwd\tcarrier/*.txt\tt_policyscope\tlegacy 4-field form\n'           > "$T_LEGACY"
T_UNKNOWN="$WS/t-unknown.txt"; printf 'repo-x\tnosuchrule\tcarrier/*.txt\tt_policyscope\ttypo rule id\n'         > "$T_UNKNOWN"
T_STAREVERY="$WS/t-starall.txt"; printf '**\tmasterpwd\tcarrier/*.txt\tt_policyscope\tmatch-everything selector\n' > "$T_STAREVERY"

runpath() {  # $1=repo dir  $2=exempt file  [$3.. extra args]
    local d="$1" x="$2"; shift 2
    OUT="$( cd "$d" && "$GATE" --path . --exempt-file "$x" "$@" 2>&1 )"; RC=$?
    printf '%s\n--- rc=%s\n%s\n' "$d $*" "$RC" "$OUT" >> "$LOG"
}

echo "== A: exemption rows are repo-scoped =="
runpath "$R1" "$T_REPOX"
[ "$RC" = 0 ] && ok "A1 row scoped to the repo it names is honoured (rc=0)" || bad "A1 rc=$RC, expected 0"
grep -q '1 scoped exemption' <<< "$OUT" && ok "A1b policy line names exactly 1 loaded row" || bad "A1b loaded-row count wrong: $(grep -c 'scoped exemption' <<< "$OUT")"
grep -q '0 row(s) not applicable' <<< "$OUT" && ok "A1c no row is inapplicable in the repo it is scoped to" || bad "A1c inapplicable count not 0: $(grep 'not applicable' <<< "$OUT")"

runpath "$R2" "$T_REPOX"
[ "$RC" = 1 ] && ok "A2 the SAME path+rule in another repo is NOT exempt (rc=1)" || bad "A2 rc=$RC, expected 1"
grep -q '1 row(s) not applicable to this repo' <<< "$OUT" && ok "A2b skipped row is counted and announced" || bad "A2b inapplicable row not reported"

runpath "$R2" "$T_STAR"
[ "$RC" = 0 ] && ok "A3 '*' is the explicit fleet-global opt-in (rc=0)" || bad "A3 rc=$RC"

OUT="$( cd "$R2" && "$GATE" --path . --exempt-file "$T_LEGACY" --quiet 2>"$WS/e4" )"; RC=$?
printf 'legacy --quiet rc=%s\n%s\n' "$RC" "$(cat "$WS/e4")" >> "$LOG"
[ "$RC" = 0 ] && ok "A4 legacy 4-field row still loads as fleet-global (rc=0)" || bad "A4 rc=$RC"
grep -q 'LEGACY 4-field form' "$WS/e4" && ok "A4b the legacy form is warned about even under --quiet" || bad "A4b no legacy warning"

runpath "$R1" "$T_UNKNOWN"
[ "$RC" = 1 ] && ok "A5 a rule id absent from the needle table is inert (stricter, rc=1)" || bad "A5 rc=$RC"
grep -q 'not in the needle table' <<< "$OUT" && ok "A5b inert row is warned about" || bad "A5b no inert-row warning"

runpath "$R1" "$T_ACME"
[ "$RC" = 0 ] && ok "A6 owner-qualified selector matches the remote's owner/name key (rc=0)" || bad "A6 rc=$RC"
runpath "$R1" "$T_BETA"
[ "$RC" = 1 ] && ok "A6b another owner's selector does NOT match (rc=1)" || bad "A6b rc=$RC"

runpath "$R3" "$T_WT9"
[ "$RC" = 0 ] && ok "A7 a worktree whose dir name differs matches by the remote's name key (rc=0)" || bad "A7 rc=$RC"

runpath "$R1" "$T_STAREVERY"
[ "$RC" = 1 ] && ok "A8 a match-everything repo selector is refused (rc=1)" || bad "A8 rc=$RC"
grep -q 'match-everything repo selector' <<< "$OUT" && ok "A8b refusal explains the refusal" || bad "A8b no refusal explanation"

runpath "$R1" "$T_REPOX" --no-exempt
[ "$RC" = 1 ] && ok "A9 --no-exempt re-audits with the policy off (rc=1)" || bad "A9 rc=$RC"

echo "== B: the policy never protects an ADDED line =="
# The carrier is COMMITTED with its literal (--no-verify) so the next edit makes it
# pre-existing: exactly the shape the policy is for.
( cd "$R1" && git add carrier/carry.txt && git commit -q --no-verify -m "carrier with its literal" ) >> "$LOG" 2>&1
printf '# benign edit, no literal added\n' >> "$R1/carrier/carry.txt"
( cd "$R1" && git add carrier/carry.txt ) >> "$LOG" 2>&1
OUT="$( cd "$R1" && "$GATE" --staged --exempt-file "$T_REPOX" 2>&1 )"; RC=$?
printf 'staged benign edit rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 0 ] && ok "B1 pre-existing literal in an exempt path passes --staged (rc=0)" || bad "B1 rc=$RC"
grep -q 'exempt:' <<< "$OUT" && ok "B1b the suppression is announced" || bad "B1b suppression not announced"

( cd "$R1" && mkcarrier carrier/carry2.txt masterpwd && git add carrier/carry2.txt ) >> "$LOG" 2>&1
OUT="$( cd "$R1" && "$GATE" --staged --exempt-file "$T_REPOX" 2>&1 )"; RC=$?
printf 'staged added rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 1 ] && ok "B2 the SAME exempt path, ADDED literal, refused at commit time (rc=1)" || bad "B2 rc=$RC"
grep -q 'literal ADDED' <<< "$OUT" && ok "B2b refusal says the literal was ADDED" || bad "B2b wording wrong"

( cd "$R1" && git commit -q --no-verify -m "adds a literal inside an exempt path" ) >> "$LOG" 2>&1
OUT="$( cd "$R1" && "$GATE" --range HEAD~1..HEAD --exempt-file "$T_REPOX" 2>&1 )"; RC=$?
printf 'range added rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 1 ] && ok "B3 --range refuses the same added literal (rc=1)" || bad "B3 rc=$RC"

OUT="$( "$GATE" --text "$R1/carrier/carry2.txt" --exempt-file "$T_REPOX" 2>&1 )"; RC=$?
printf 'text no repo-relative path rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 1 ] && ok "B4 --text (no repo-relative path) cannot be covered by a path glob (rc=1)" || bad "B4 rc=$RC"

echo "== C: range choice for a pushed ref =="
R4="$WS/c/w"; mkdir -p "$R4"
( cd "$R4" && git init -q . && git remote add origin https://example.invalid/x.git ) >> "$LOG" 2>&1
( cd "$R4" && for i in 1 2 3; do printf 'line %s\n' "$i" > f.txt; git add f.txt; git commit -q -m "c$i"; done ) >> "$LOG" 2>&1
TIP="$( git -C "$R4" rev-parse HEAD )"
BASE="$( git -C "$R4" rev-parse HEAD~2 )"
MID="$( git -C "$R4" rev-parse HEAD~1 )"
ZERO=0000000000000000000000000000000000000000

hookrun() {  # $1=local sha  $2=remote sha  [$3.. env overrides as KEY=VAL]
    local l="$1" r="$2"; shift 2
    # git runs the hook with cwd = the repository being pushed, and every probe in the
    # hook is relative to that — so the harness must invoke it the same way.
    HOUT="$( cd "$R4" && printf '%s %s %s %s\n' refs/heads/x "$l" refs/heads/x "$r" \
             | env CRED_GATE_RANGE_NOTICE=1 "$@" bash "$HOOKS/pre-push" origin https://example.invalid/x.git 2>&1 )"
    printf 'pre-push %s..%s %s\n%s\n' "$r" "$l" "$*" "$HOUT" >> "$LOG"
}

git -C "$R4" update-ref refs/remotes/origin/master "$BASE"
hookrun "$TIP" "$ZERO"
grep -q "source=remote-tracking" <<< "$HOUT" && ok "C1 with remote-tracking refs the range is what the push introduces" || bad "C1 no remote-tracking range (output: $(grep -c 'range for' <<< "$HOUT") lines)"
grep -q "$BASE\.\.$TIP" <<< "$HOUT" && ok "C1b the range is exactly <published-base>..<tip>" || bad "C1b unexpected range"
grep -q '~50\.\.' <<< "$HOUT" && bad "C1c the 50-commit window was used despite remote knowledge" || ok "C1c no inherited-history window when remote state is known"

git -C "$R4" update-ref -d refs/remotes/origin/master
hookrun "$TIP" "$ZERO"
grep -q 'no remote-tracking knowledge' <<< "$HOUT" && ok "C2 with NO remote knowledge the fail-closed window is announced" || bad "C2 no disclosure"
grep -q "$TIP~50\.\.$TIP" <<< "$HOUT" && ok "C2b the window is <tip>~<NEW_REF_WINDOW>..<tip> (default 50)" || bad "C2b unexpected window"
grep -q 'git fetch' <<< "$HOUT" && ok "C2c the notice names the remedy (fetch / pre-create the ref)" || bad "C2c remedy missing"

hookrun "$TIP" "$ZERO" HERMES_NEW_REF_WINDOW=3
grep -q "$TIP~3\.\.$TIP" <<< "$HOUT" && ok "C3 the window is configurable per invocation (HERMES_NEW_REF_WINDOW=3)" || bad "C3 override ignored"

hookrun "$TIP" "$MID"
grep -q 'source=remote-ref' <<< "$HOUT" && ok "C4 an existing remote ref is judged from the remote sha git supplied" || bad "C4 remote-ref range not used"

echo "== D: the needle table is never regenerated blind =="
mkdir -p "$WS/d"
OUT="$( python3 "$HOOKS/build-cred-needles.py" --out "$WS/d/t.txt" 2>&1 )"; RC=$?
printf 'bare run rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 0 ] && ok "D1 a bare run exits 0" || bad "D1 rc=$RC"
[ -f "$WS/d/t.txt.candidate" ] && ok "D1b it wrote <table>.candidate" || bad "D1b no candidate written"
[ ! -f "$WS/d/t.txt" ] && ok "D1c the live table was NOT created/replaced" || bad "D1c live table replaced by a bare run"
grep -q 'CANDIDATE' <<< "$OUT" && ok "D1d output says CANDIDATE (the operator sees it is not installed)" || bad "D1d wording missing"
grep -q 'DELTA' <<< "$OUT" && ok "D1e output carries the delta" || bad "D1e no delta report"

OUT="$( python3 "$HOOKS/build-cred-needles.py" --check --out "$TBL" 2>&1 )"; RC=$?
printf 'check live rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 0 ] && grep -q 'CHECK: up to date' <<< "$OUT" && ok "D2 --check on the deployed table is read-only and current" || bad "D2 --check rc=$RC ($(tail -1 <<< "$OUT"))"

grep -v '^#' "$TBL" | head -n -1 > "$WS/d/stale.txt"
OUT="$( python3 "$HOOKS/build-cred-needles.py" --check --out "$WS/d/stale.txt" 2>&1 )"; RC=$?
printf 'check stale rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 1 ] && yes="D3 a table missing a rule is reported STALE (rc=1)" && ok "$yes" || bad "D3 rc=$RC"
grep -q 'would NEWLY BLOCK' <<< "$OUT" && ok "D3b the delta names what would newly block" || bad "D3b delta missing on stale"

OUT="$( python3 "$HOOKS/build-cred-needles.py" --install --out "$WS/d/inst.txt" 2>&1 )"; RC=$?
printf 'install rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
WANT="$( sed -n 's/^needle table: \([0-9]*\) literals/\1/p' <<< "$OUT" )"
GOT="$( grep -c $'\t' "$WS/d/inst.txt" 2>/dev/null || echo 0 )"
[ "$RC" = 0 ] && [ -f "$WS/d/inst.txt" ] && [ "$WANT" = "$GOT" ] \
    && ok "D4 --install replaces the table ($GOT rules, matching the generated set)" \
    || bad "D4 rc=$RC want=$WANT got=$GOT"

echo "== E: the enforced set is the VERSIONED exclusion policy =="
EX="${CRED_POLICYSCOPE_EXCLUDE:-$HOOKS/cred-needles-exclude.txt}"
mkdir -p "$WS/e"
ID="$( grep -v '^#' "$TBL" | grep . | head -1 | cut -f1 )"
exrow() { printf '%s\tt_3f2c9f1d\t%s\n' "$1" "$2"; }
exrow "$ID" "synthetic exclusion for the harness" > "$WS/e/one.txt"
: > "$WS/e/none.txt"

OUT="$( python3 "$HOOKS/build-cred-needles.py" --out "$WS/e/t.txt" \
        --exclude-file "$WS/e/one.txt" 2>&1 )"; RC=$?
printf 'excluded id=%s rc=%s\n%s\n' "$ID" "$RC" "$OUT" >> "$LOG"
[ "$RC" = 0 ] && ok "E1 excluded run exits 0" || bad "E1 rc=$RC"
grep -q "^$ID	" "$WS/e/t.txt.candidate" \
    && bad "E1b an EXCLUDED id is still in the generated table" \
    || ok "E1b an excluded id is absent from the generated table"
grep -q 'EXCLUDED (1)' <<< "$OUT" && ok "E1c the exclusion is announced" || bad "E1c no EXCLUDED line"
grep -q "id=$ID" <<< "$OUT" && ok "E1d the announced row names the id (never a value)" || bad "E1d announcement does not name the id"

OUT="$( python3 "$HOOKS/build-cred-needles.py" --out "$WS/e/t2.txt" \
        --exclude-file "$WS/e/none.txt" 2>&1 )"
grep -q "^$ID	" "$WS/e/t2.txt.candidate" \
    && ok "E2 with no exclusion policy the SAME id is enforced (the file is what removes it)" \
    || bad "E2 the id is missing without any exclusion — not the policy's doing"

exrow "nosuchrule_3f2c9f1d" "typo must never widen the policy" > "$WS/e/inert.txt"
OUT="$( python3 "$HOOKS/build-cred-needles.py" --out "$WS/e/t3.txt" \
        --exclude-file "$WS/e/inert.txt" 2>&1 )"; RC=$?
printf 'inert rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
[ "$RC" = 0 ] && ok "E3 an exclusion row for an unknown id still exits 0" || bad "E3 rc=$RC"
grep -q 'matches no rule' <<< "$OUT" && ok "E3b the inert row is warned about" || bad "E3b no inert warning"
cmp -s "$WS/e/t3.txt.candidate" "$WS/e/t2.txt.candidate" \
    && ok "E3c the inert row changes nothing (a typo can only be stricter)" \
    || bad "E3c the inert row changed the generated table"

if [ -s "$EX" ]; then
    N_ROWS=0; N_LEAKED=0
    while IFS=$'\t' read -r rid _card _why; do
        [ -n "${rid:-}" ] || continue
        N_ROWS=$((N_ROWS + 1))
        grep -q "^$rid	" "$TBL" && N_LEAKED=$((N_LEAKED + 1))
    done < <( grep -v '^#' "$EX" | grep . )
    [ "$N_ROWS" -gt 0 ] && ok "E4 the versioned exclusion policy has rows ($N_ROWS)" || bad "E4 the policy file has no rows"
    [ "$N_LEAKED" = 0 ] && ok "E4b no excluded id is enforced in the deployed table" \
        || bad "E4b $N_LEAKED excluded id(s) are still in $TBL"
    grep -q '^# excluded=' "$TBL" && ok "E4c the table header records its exclusion count" || bad "E4c no '# excluded=' header"
    OUT="$( python3 "$HOOKS/build-cred-needles.py" --check --out "$TBL" --exclude-file "$EX" 2>&1 )"; RC=$?
    printf 'check vs versioned policy rc=%s\n%s\n' "$RC" "$OUT" >> "$LOG"
    [ "$RC" = 0 ] && grep -q 'CHECK: up to date' <<< "$OUT" \
        && ok "E5 the deployed table is current against the VERSIONED exclusion policy" \
        || bad "E5 deployed table != versioned policy applied to the source (re-install it): $(head -1 <<< "$OUT")"
else
    bad "E4 no versioned exclusion policy at $EX"
fi

echo "== leak guard: no needle value anywhere in the captured output =="
grep -qF -f "$LIT" "$LOG" && bad "a retired literal appeared in the harness output" \
    || ok "no needle value appears in any captured byte ($(wc -c < "$LOG") bytes checked)"

echo ""
echo "== summary: $PASS passed, $FAIL failed =="
echo "   workspace: $WS"
[ "$FAIL" -eq 0 ]
