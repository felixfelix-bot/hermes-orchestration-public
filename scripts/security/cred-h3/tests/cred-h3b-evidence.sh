#!/usr/bin/env bash
# cred-h3b-evidence.sh — BEFORE/AFTER evidence harness for card t_0d27779f
# (CRED-H3b: the legacy class scan printed matched credential VALUES on refusal,
# and its range pass refused legitimate pushes on pattern shapes that code, prose
# and doc tables produce).
#
# What it measures, with real `git push` invocations against local bare remotes:
#
#   DoD 1  a refusal must not reproduce the value it names.
#          1a  a pushed RANGE ADDS a retired literal         -> must be refused,
#                                                              zero needle values printed
#          1b  a retired literal sits on a REMOVED line      -> must push clean,
#              (tip tree clean)                                 and in the BEFORE hooks this
#                                                               is the leak that was measured
#          1c  a class-shaped credential (AKIA) added        -> must be refused with a
#                                                               fingerprint, never the value
#   DoD 2  the historical false-positive classes must not block:
#          the real scrub branch, hooks ON, to a local bare remote.
#          2a  the branch as it stands
#          2b  a throwaway branch with the same commits whose TIP-TREE literals are
#              masked  -> must push (rc=0, remote advances); the same range is
#              refused by the BEFORE hooks and the refusal PRINTS a needle value.
#   DoD 3  fail-closed is covered by the assertion harnesses:
#          tests/hooktest.sh §10/§11 and tests/realgate.sh §8.
#
# BEFORE = the hooks as deployed immediately before this card's change,
#          reconstructed from the installer's own backups (the real prior
#          artifact, not a re-implementation of it).  If no complete backup set is
#          present, the BEFORE half is SKIPPED with a note and only the AFTER
#          properties (which are the DoD) are judged.
# AFTER  = the versioned hooks in ../hooks (byte-identical to ~/.git-hooks after
#          install-cred-gate.sh).
#
# NOTHING here prints a credential value: only rc, byte sizes, hit counts,
# pattern ids, sha256/12 fingerprints and file:line.  Raw captures are kept under
# $WS for inspection.
#
# usage: cred-h3b-evidence.sh            # exits 0 iff every judged property holds
# knobs: CRED_H3B_HOOKS (deployed dir), CRED_H3B_BEFORE (before dir, opt),
#        CRED_H3B_REPO, CRED_H3B_BRANCH, CRED_H3B_WS, CRED_H3B_SKIP_2B=1
set -uo pipefail

B="${CRED_H3B_HOOKS:-$HOME/.git-hooks}"
TBL="$B/cred-needles.txt"
WS="${CRED_H3B_WS:-${TMPDIR:-/tmp}/cred-h3b-evidence}"
REPO="${CRED_H3B_REPO:-$HOME/hermes-orchestration}"
BRANCH="${CRED_H3B_BRANCH:-pr/secret-scrub-2026-09-16}"
NEW="$B"
OLD="${CRED_H3B_BEFORE:-$WS/before-hooks}"
TESTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MASK="$TESTS/mask-cred-literals.py"
CLONE="$WS/scrubproof"

# Synthetic, PATTERN-SHAPED AWS fixture, assembled from two pieces so that this
# file itself can never be matched by the catalogue rule it exercises.
# gitleaks:allow (below) — the assembled value is synthetic; the directive keeps
# the fleet's secret scanners reporting zero on this tree.
KEYPFX="AKIA"; KEYSUF="3NXH7WVQ2LKPDZR5"; AKIA="${KEYPFX}${KEYSUF}"  # gitleaks:allow

FAILS=0
verdict() {   # $1 = ok|bad, $2 = claim
    if [ "$1" = ok ]; then printf 'PASS  %s\n' "$2"
    else                   printf 'FAIL  %s\n' "$2"; FAILS=$((FAILS + 1)); fi
}
note() { printf '      %s\n' "$*"; }

needle_values() { grep -v '^#' "$TBL" 2>/dev/null | cut -f2; }
count_needle_leaks() { grep -cF -f <(needle_values) "$1" 2>/dev/null || true; }
# which gates fired? (marker presence only — never the matched text)
why() { local f="$1" s=""
    grep -q 'SECRET-CLASS' "$f" && s="${s}class-range "
    grep -q 'ADVISORY in push range' "$f" && s="${s}advisory-report "
    grep -q 'CRED-GATE' "$f" && s="${s}literal-gate "
    grep -q 'tree being pushed' "$f" && s="${s}tree "
    grep -q 'class-pattern scan unusable' "$f" && s="${s}fail-closed "
    echo "${s:-<none>}"; }

rm -rf "$WS"; mkdir -p "$WS"

if [ ! -r "$TBL" ]; then
    echo "cannot read the needle table: $TBL (the fleet literal gate installs it)" >&2
    exit 2
fi
if [ ! -x "$NEW/cred_gate.sh" ] || [ ! -r "$NEW/secret-patterns.txt" ]; then
    echo "the deployed hook set at $B is incomplete; run install-cred-gate.sh" >&2
    exit 2
fi

# ---- reconstruct the BEFORE hook set from the installer's backups ----------
HAVE_BEFORE=no
if [ ! -x "$OLD/pre-push" ]; then
    for cand in $(ls -1t "$B"/pre-push.bak-* 2>/dev/null); do
        stamp="${cand##*.bak-}"
        if [ -f "$B/pre-commit.bak-$stamp" ] && [ -f "$B/cred-gate.conf.bak-$stamp" ] \
           && [ -f "$B/secret-patterns.txt.bak-$stamp" ]; then
            mkdir -p "$OLD"
            for f in pre-push pre-commit secret-patterns.txt cred-gate.conf; do
                cp -p "$B/$f.bak-$stamp" "$OLD/$f"
            done
            cp -p "$B/cred_gate.sh" "$B/cred-needles.txt" "$B/secret-allowlist.txt" \
                  "$B/cred-exempt.txt" "$OLD/" 2>/dev/null
            chmod +x "$OLD/pre-push" "$OLD/pre-commit" "$OLD/cred_gate.sh"
            HAVE_BEFORE=yes
            echo "BEFORE hook set rebuilt from installer backups (stamp $stamp)"
            break
        fi
    done
fi
[ "$HAVE_BEFORE" = yes ] || echo "NOTE: no complete installer backup set at $B — BEFORE half SKIPPED"

echo
echo "=== hooks under test ==="
if [ "$HAVE_BEFORE" = yes ]; then
    printf 'BEFORE  %s\n' "$OLD"
    printf '        pre-push bytes=%s sha256/12=%s\n' \
           "$(wc -c < "$OLD/pre-push")" "$(sha256sum < "$OLD/pre-push" | cut -c1-12)"
    printf '        catalogue bytes=%s sha256/12=%s\n' \
           "$(wc -c < "$OLD/secret-patterns.txt")" "$(sha256sum < "$OLD/secret-patterns.txt" | cut -c1-12)"
fi
printf 'AFTER   %s\n' "$NEW"
printf '        pre-push bytes=%s sha256/12=%s\n' \
       "$(wc -c < "$NEW/pre-push")" "$(sha256sum < "$NEW/pre-push" | cut -c1-12)"
printf '        catalogue bytes=%s sha256/12=%s\n' \
       "$(wc -c < "$NEW/secret-patterns.txt")" "$(sha256sum < "$NEW/secret-patterns.txt" | cut -c1-12)"
printf 'retired literals in the gate table: %s\n' "$(needle_values | grep -c .)"
echo

# ---- fixtures (values withheld from every printed line) --------------------
python3 - "$TBL" "$WS" "$AKIA" <<'PY'
import sys
tbl, ws, akia = sys.argv[1], sys.argv[2], sys.argv[3]
by = {}
for line in open(tbl):
    if line.startswith('#') or not line.strip():
        continue
    rid, lit = line.rstrip('\n').split('\t', 1)
    by[rid] = lit
open(f"{ws}/clean.txt", 'w').write("ordinary prose, no credentials\n")
open(f"{ws}/needle_added.txt", 'w').write(f'notes: password = "{by["masterpwd"]}"\n')
open(f"{ws}/needle_removed.txt", 'w').write(
    f'# history\npassword = "{by["masterpwd"]}"\nkey: {by["nsec1"]}\n')
open(f"{ws}/needle_removed_clean.txt", 'w').write("# history (scrubbed)\n")
open(f"{ws}/class_secret.txt", 'w').write(f'aws_access_key_id = "{akia}"\n')
print("fixtures ready (values withheld from all output)")
PY

# ---- the local-remote cases -----------------------------------------------
# run_case LABEL HOOKSDIR MODE -> sets RC_N, NEEDLE_N, CLASS_N, GATES, OUT
run_case() {
    local label="$1" hooks="$2" mode="$3" R="$WS/$1"
    rm -rf "$R"; mkdir -p "$R"
    git init -q --bare "$R/rem.git"
    git init -q -b main "$R/repo" >/dev/null
    cd "$R/repo" || exit 2
    git config user.name evidence; git config user.email evidence@localhost
    git remote add origin "$R/rem.git"
    cp "$WS/clean.txt" clean.txt && git add clean.txt && git commit -q -m "c0 clean"
    git -c core.hooksPath="$hooks" push -q origin main >/dev/null 2>&1
    case "$mode" in
        needle_added)
            cp "$WS/needle_added.txt" leak.txt
            git add leak.txt && git commit -q --no-verify -m "adds a retired literal" ;;
        needle_removed)
            cp "$WS/needle_removed.txt" hist.txt
            git add hist.txt && git commit -q --no-verify -m "historic copy of a retired literal"
            # seed the remote with the already-published state (the history that
            # exists upstream), then scrub it in the next commit
            git -c core.hooksPath="$hooks" push -q --no-verify origin main >/dev/null 2>&1
            cp "$WS/needle_removed_clean.txt" hist.txt
            git add hist.txt && git commit -q --no-verify -m "scrub it again (tip tree clean)" ;;
        class_secret)
            cp "$WS/class_secret.txt" cls.txt
            git add cls.txt && git commit -q --no-verify -m "adds a class-shaped credential" ;;
    esac
    OUT="$R/push.out"
    git -c core.hooksPath="$hooks" push origin main >"$OUT" 2>&1
    RC_N=$?
    NEEDLE_N="$(count_needle_leaks "$OUT")"
    CLASS_N="$(grep -cF "$AKIA" "$OUT" 2>/dev/null || true)"
    GATES="$(why "$OUT")"
    printf '  %-22s rc=%-3s bytes=%-6s needle-values-printed=%-3s class-value-printed=%-3s gates=%s\n' \
           "$label" "$RC_N" "$(wc -c < "$OUT")" "$NEEDLE_N" "$CLASS_N" "$GATES"
}

echo "=== DoD 1a: the pushed RANGE ADDS a retired literal (refuse, value withheld) ==="
if [ "$HAVE_BEFORE" = yes ]; then
    run_case before_1a "$OLD" needle_added; B1A_RC=$RC_N; B1A_LEAK=$NEEDLE_N
fi
run_case after_1a "$NEW" needle_added; A1A_RC=$RC_N; A1A_LEAK=$NEEDLE_N
echo

echo "=== DoD 1b: a retired literal sits on a REMOVED line (tip tree clean) ==="
B1B_LEAK=-1; B1B_RC=-1
if [ "$HAVE_BEFORE" = yes ]; then
    run_case before_1b "$OLD" needle_removed; B1B_RC=$RC_N; B1B_LEAK=$NEEDLE_N
fi
run_case after_1b "$NEW" needle_removed; A1B_RC=$RC_N; A1B_LEAK=$NEEDLE_N
echo

echo "=== DoD 1c: a class-shaped secret added in the range (fingerprint, not the text) ==="
B1C_LEAK=-1
if [ "$HAVE_BEFORE" = yes ]; then
    run_case before_1c "$OLD" class_secret; B1C_RC=$RC_N; B1C_LEAK=$CLASS_N
fi
run_case after_1c "$NEW" class_secret; A1C_RC=$RC_N; A1C_LEAK=$CLASS_N
echo

echo "=== DoD 1 verdicts (redaction) ==="
verdict "$([ "$A1A_RC" -ne 0 ] && echo ok || echo bad)" \
        "a range ADDING a retired literal is refused (rc=$A1A_RC)"
verdict "$([ "$A1A_LEAK" = 0 ] && echo ok || echo bad)" \
        "the refusal prints ZERO needle values (DoD 1 core claim)"
verdict "$([ "$A1B_LEAK" = 0 ] && echo ok || echo bad)" \
        "a removal-only range is not refused AND prints zero needle values (rc=$A1B_RC)"
verdict "$([ "$A1C_RC" -ne 0 ] && [ "$A1C_LEAK" = 0 ] && echo ok || echo bad)" \
        "a class-shaped credential is refused without printing its value (rc=$A1C_RC)"
if [ "$HAVE_BEFORE" = yes ]; then
    note "BEFORE, same three cases: 1a rc=$B1A_RC leak=$B1A_LEAK | 1b rc=$B1B_RC leak=$B1B_LEAK | 1c rc=$B1C_RC leak=$B1C_LEAK"
    verdict "$([ "$B1B_LEAK" -gt 0 ] && echo ok || echo bad)" \
            "the BEFORE hooks reproduced a retired value (the leak this card fixes)"
fi
echo

echo "=== DoD 2: the real scrub branch ($BRANCH), hooks ON, to a local bare remote ==="
if git -C "$REPO" rev-parse --verify -q "$BRANCH" >/dev/null; then
    TIP="$(git -C "$REPO" rev-parse "$BRANCH")"
    BASE="$(git -C "$REPO" merge-base origin/master "$BRANCH")"
    echo "branch tip=$TIP  merge-base with origin/master=$BASE"
    rm -rf "$WS/upstream.git"; git init -q --bare "$WS/upstream.git"
    git --git-dir="$WS/upstream.git" fetch -q "$REPO" "+$BASE:refs/heads/master" \
        || { echo "seeding the local upstream failed" >&2; exit 2; }
    echo "local upstream seeded with master=$BASE (models origin, which already has it)"
    echo
    echo "-- 2a: the branch as it stands (its tip tree carries retired doc literals)"
    for WHICH in before after; do
        H=$([ "$WHICH" = before ] && echo "$OLD" || echo "$NEW")
        [ "$WHICH" = before ] && [ "$HAVE_BEFORE" != yes ] && continue
        git -C "$REPO" -c core.hooksPath="$H" push "$WS/upstream.git" \
            "$BRANCH:refs/heads/scrub-untouched" > "$WS/2a-$WHICH.out" 2>&1
        RC=$?
        printf '   %-7s rc=%-3s bytes=%-6s needle-values-printed=%-3s gates=%s\n' \
               "$WHICH" "$RC" "$(wc -c < "$WS/2a-$WHICH.out")" \
               "$(count_needle_leaks "$WS/2a-$WHICH.out")" "$(why "$WS/2a-$WHICH.out")"
    done
    echo
    echo "-- 2b: a throwaway branch (same commits, tip-tree literals masked)"
    if [ -x "$MASK" ]; then
        git clone -q --shared --no-checkout "$REPO" "$CLONE" >/dev/null 2>&1 \
            || { echo "clone failed" >&2; exit 2; }
        cd "$CLONE" || exit 2
        git checkout -q -b scrub-proof "origin/$BRANCH"
        FILES="$("$NEW/cred_gate.sh" --tree HEAD --quiet 2>&1 \
                 | sed -n 's/^ *committed file at [^:]*: //p' | sort -u)"
        echo "   files carrying a retired literal at the tip: $(printf '%s\n' "$FILES" | grep -c .)"
        # shellcheck disable=SC2086
        "$MASK" mask $FILES | sed 's/^/     /'
        find . -name '*.bak-*' -newer .git/HEAD -delete 2>/dev/null
        find . -name '*.bak-20*' -delete 2>/dev/null
        git add -A
        git commit -q -m "scrub: replace retired doc-fixture literals with the placeholder" \
            > "$WS/2b-commit.out" 2>&1
        CRC=$?
        if [ "$CRC" -ne 0 ]; then
            echo "   the scrub commit was refused by the live pre-commit hook (rc=$CRC):"
            sed -n '1,6p' "$WS/2b-commit.out" | sed 's/^/     /'
            git commit -q --no-verify -m "scrub: replace retired doc-fixture literals with the placeholder"
            echo "   committed with --no-verify; the PUSH below runs every gate"
        fi
        "$NEW/cred_gate.sh" --tree HEAD --quiet > "$WS/2b-tree.out" 2>&1
        echo "   cred_gate.sh --tree HEAD rc=$? (0 = the pushed tip tree is clean)"
        for WHICH in before after; do
            H=$([ "$WHICH" = before ] && echo "$OLD" || echo "$NEW")
            [ "$WHICH" = before ] && [ "$HAVE_BEFORE" != yes ] && continue
            git -c core.hooksPath="$H" push "$WS/upstream.git" \
                HEAD:refs/heads/scrub-proof > "$WS/2b-$WHICH.out" 2>&1
            RC=$?
            SHA="$(git --git-dir="$WS/upstream.git" rev-parse --verify -q scrub-proof 2>/dev/null || echo none)"
            printf '   %-7s rc=%-3s bytes=%-6s needle-values-printed=%-3s remote=%s gates=%s\n' \
                   "$WHICH" "$RC" "$(wc -c < "$WS/2b-$WHICH.out")" \
                   "$(count_needle_leaks "$WS/2b-$WHICH.out")" \
                   "$([ "$SHA" = "$(git rev-parse HEAD)" ] && echo "advanced to the pushed tip" || echo "$SHA")" \
                   "$(why "$WS/2b-$WHICH.out")"
            if [ "$WHICH" = after ]; then A2B_RC=$RC; A2B_LEAK="$(count_needle_leaks "$WS/2b-$WHICH.out")"; A2B_ADV=no
                [ "$SHA" = "$(git rev-parse HEAD)" ] && A2B_ADV=yes
            else B2B_RC=$RC; B2B_LEAK="$(count_needle_leaks "$WS/2b-$WHICH.out")"; fi
        done
    else
        echo "   SKIPPED: $MASK not executable"
        A2B_RC=99; A2B_LEAK=-1; A2B_ADV=no; B2B_RC=-1; B2B_LEAK=-1
    fi
else
    echo "SKIPPED: $REPO has no $BRANCH"
    A2B_RC=99; A2B_LEAK=-1; A2B_ADV=no; B2B_RC=-1; B2B_LEAK=-1
fi
echo

echo "=== DoD 2 verdicts (the false-positive classes must not block) ==="
verdict "$([ "$A2B_RC" = 0 ] && echo ok || echo bad)" \
        "the same commits with a clean tip tree PUSH with hooks ON (rc=$A2B_RC)"
verdict "$([ "$A2B_ADV" = yes ] && echo ok || echo bad)" \
        "the local remote advanced to the pushed tip (the branch is publishable)"
verdict "$([ "$A2B_LEAK" = 0 ] && echo ok || echo bad)" \
        "the push output prints zero needle values (advisory findings are fingerprints)"
if [ "$HAVE_BEFORE" = yes ]; then
    note "BEFORE, same push: rc=$B2B_RC needle-values-printed=$B2B_LEAK (refused, value reproduced)"
    verdict "$([ "$B2B_RC" -ne 0 ] && [ "$B2B_LEAK" -gt 0 ] && echo ok || echo bad)" \
            "the BEFORE hooks refused that push AND printed a retired value"
fi
echo

echo "=== DoD 3: fail-closed (asserted by the other harnesses) ==="
# t_65604182 (review finding 10): the nested harnesses must judge the SAME
# revision this harness is judging. Without the knob they read the live
# ~/.git-hooks, so "DoD 3" reported whatever revision happened to be deployed
# (observed 2026-09-23: two FAILs that belonged to the live set, not to the
# revision under test). realgate also needs the global config, so point it at a
# scratch global whose core.hooksPath is $NEW.
NESTED_GC="$WS/nested-global.gitconfig"
[ -f "$HOME/.gitconfig" ] && cp "$HOME/.gitconfig" "$NESTED_GC" || : > "$NESTED_GC"
git config --file "$NESTED_GC" core.hooksPath "$NEW"
for t in hooktest realgate; do
    if [ -x "$TESTS/$t.sh" ]; then
        if GIT_HOOKS_DIR="$NEW" GIT_CONFIG_GLOBAL="$NESTED_GC" \
           timeout 900 bash "$TESTS/$t.sh" > "$WS/$t.out" 2>&1; then
            printf 'PASS  %s.sh: %s\n' "$t" "$(grep 'summary' "$WS/$t.out" | tail -1)"
        else
            printf 'FAIL  %s.sh: %s\n' "$t" "$(grep -m1 'FAIL' "$WS/$t.out" || tail -1 "$WS/$t.out")"
            FAILS=$((FAILS + 1))
        fi
    fi
done
echo
echo "=== raw captures kept for inspection (never printed here): $WS ==="
printf '=== summary: %s FAILED ===\n' "$FAILS"
exit $((FAILS > 0 ? 1 : 0))
