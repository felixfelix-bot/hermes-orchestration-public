#!/usr/bin/env bash
# hookperf.sh — hermetic PERFORMANCE regression gate for the fleet secret-scan
# hooks (2026-10-08 hook-cost remediation).
#
# Why this exists
# ---------------
# The pre-commit class scan used to run `grep -nP -- "$pattern" "$file"` inside a
# pattern x file double loop: (N_patterns x N_files) subprocesses, each re-reading
# a whole staged file. A 100+-file merge commit exceeded 9 MINUTES and blocked the
# merge train (balloon-fresh, 2026-10-08). pre-push regenerated the full history
# diff once per pattern. This harness fails if either design returns.
#
# What it asserts (byte-for-byte hermetic — no live needles, no network):
#   1. a 123-file commit through the REAL pre-commit hook is ALLOWED, under a
#      wall-clock budget AND a subprocess-count budget (the old design is O(123 x P))
#   2. a synthetic AKIA-shaped value staged is still REFUSED, fingerprint-only
#      (the perf fix must not blind the scan)
#   3. a clean push through the REAL pre-push hook performs a bounded number of
#      `git log` walks (the old design is one per pattern)
#
# Usage:
#   bash scripts/security/cred-h3/tests/hookperf.sh
#   CRED_HOOKPERF_WS=/tmp/x bash ...   # reuse a scratch dir (it IS wiped)
#   CRED_HOOKPERF_STRICT=0 bash ...    # print numbers but do not fail on budget
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOOKS="${CRED_HOOKPERF_HOOKS:-$HERE/../hooks}"
WS="${CRED_HOOKPERF_WS:-$(mktemp -d "${TMPDIR:-/tmp}/cred-hookperf.XXXXXX")}"
STRICT="${CRED_HOOKPERF_STRICT:-1}"
N_FILES="${CRED_HOOKPERF_N_FILES:-123}"
N_PATTERNS=40
TIME_BUDGET_MS="${CRED_HOOKPERF_TIME_MS:-8000}"
CALL_BUDGET="${CRED_HOOKPERF_CALLS:-120}"
# clean-push `grep` budget: preflight is O(N_patterns) for both designs; the old
# pre-push added one grep per pattern over the added-lines file, so it costs ~2N
# while the prefilter costs ~N+4.
GREP_BUDGET="${CRED_HOOKPERF_GREPS:-$((N_PATTERNS + 15))}"
PASS=0; FAIL=0
ok()  { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }

[ -n "${CRED_HOOKPERF_WS:-}" ] && rm -rf "$WS"
mkdir -p "$WS/hooks" "$WS/shim" "$WS/repo"
cp "$HOOKS/pre-commit" "$HOOKS/pre-push" "$WS/hooks/"
chmod +x "$WS/hooks/"*

# catalogue: N synthetic patterns (never match the clean corpus) + one real one
: > "$WS/hooks/secret-patterns.txt"
i=0
while [ "$i" -lt "$N_PATTERNS" ]; do
    i=$((i + 1))
    printf 'SYNTH_PATTERN_%02d_[A-Z0-9]{16}\n' "$i" >> "$WS/hooks/secret-patterns.txt"
done
printf 'AKIA[0-9A-Z]{16}\n' >> "$WS/hooks/secret-patterns.txt"
: > "$WS/hooks/secret-allowlist.txt"
cat > "$WS/hooks/cred-gate.conf" <<'CONF'
LITERAL_GATE=off
LEGACY_PATTERN_SCAN=on
CHAIN_REPO_HOOKS=off
CONF

# subprocess-count shims: record every git/grep/awk/sed/head/sha256sum call the
# hook makes, then exec the real binary. The counter path is baked in (not an
# env var) so it survives however git passes the environment to its hooks.
COUNT="$WS/count"; : > "$COUNT"
for b in git grep awk sed head sha256sum; do
    real="$(command -v "$b")" || continue
    cat > "$WS/shim/$b" <<SHIM
#!/usr/bin/env bash
printf '%s %s\n' "$b" "\${1:-}" >> "$COUNT"
exec "$real" "\$@"
SHIM
    chmod +x "$WS/shim/$b"
done

now_ms() {
    if [ -n "${EPOCHREALTIME:-}" ]; then
        local t="${EPOCHREALTIME/./}"
        printf '%s' "$(( ${t:0:${#t}-3} ))"
    else
        printf '%s' "$(( $(date +%s) * 1000 ))"
    fi
}

cd "$WS/repo"
git init -q
git symbolic-ref HEAD refs/heads/main
git config user.email hookperf@localhost
git config user.name hookperf
git config commit.gpgsign false
git config core.hooksPath "$WS/hooks"

# --- 1. a 123-file commit (merge-commit scale) ------------------------------
i=0
while [ "$i" -lt "$N_FILES" ]; do
    i=$((i + 1))
    printf 'ordinary documentation line\nvalue_%d = 1\nmore prose\n' "$i" \
        > "f$(printf '%03d' "$i").txt"
done
git add -A >/dev/null 2>&1
: > "$COUNT"
t0="$(now_ms)"
PATH="$WS/shim:$PATH" git commit -q -m "123-file merge-rate commit" >"$WS/commit.out" 2>&1
rc=$?
t1="$(now_ms)"
ms=$(( t1 - t0 ))
calls="$(wc -l < "$COUNT")"
printf '      %d-file commit: rc=%s  %dms  %s subprocesses\n' "$N_FILES" "$rc" "$ms" "$calls"

if [ "$rc" -eq 0 ]; then ok "123-file commit is ALLOWED"; else
    bad "123-file commit was REFUSED (rc=$rc)"; sed -n 1,8p "$WS/commit.out" | sed 's/^/      /'; fi
if [ "$ms" -le "$TIME_BUDGET_MS" ] || [ "$STRICT" != 1 ]; then
    ok "commit within wall-clock budget (${ms}ms <= ${TIME_BUDGET_MS}ms)"
else
    bad "commit exceeded wall-clock budget (${ms}ms > ${TIME_BUDGET_MS}ms)"
fi
if [ "$calls" -le "$CALL_BUDGET" ] || [ "$STRICT" != 1 ]; then
    ok "commit within subprocess budget (${calls} <= ${CALL_BUDGET}; O(N_files) not O(N_files x $N_PATTERNS))"
else
    bad "commit exceeded subprocess budget (${calls} > ${CALL_BUDGET}) — the O(patterns x files) loop is back"
fi

# --- 2. positive control: the scan still blocks a real secret shape ---------
# The synthetic value is split so THIS source never carries a contiguous
# AKIA-shaped literal (which the fleet's own class scan would flag on push).
AKIA_A="AKIA""1QAZ2WSX3EDC4RFV"
printf 'aws_access_key_id = "%s"\n' "$AKIA_A" > aws.txt
git add aws.txt
: > "$COUNT"
t0="$(now_ms)"
PATH="$WS/shim:$PATH" git commit -q -m "would stage a class-shaped credential" >"$WS/block.out" 2>&1
rc=$?
t1="$(now_ms)"
ms=$(( t1 - t0 ))
printf '      secret commit: rc=%s  %dms\n' "$rc" "$ms"
if [ "$rc" -ne 0 ]; then ok "a class-shaped credential is still REFUSED"; else
    bad "a class-shaped credential was ALLOWED (the perf fix blinded the scan)"; fi
if grep -q 'sha256/12=' "$WS/block.out"; then ok "  refusal carries a sha256/12 fingerprint"; else
    bad "  refusal has no fingerprint"; fi
if grep -q "$AKIA_A" "$WS/block.out"; then
    bad "  the matched VALUE appears in the refusal"; else
    ok "  matched value withheld from the refusal"; fi
git reset -q HEAD aws.txt 2>/dev/null; rm -f aws.txt

# --- 3. pre-push: bounded `git log` walks for a clean push ------------------
git init -q --bare "$WS/remote.git"
git remote add origin "$WS/remote.git"
PATH="$WS/shim:$PATH" git push -q origin main >"$WS/push0.out" 2>&1
printf 'second push content\n' > second.txt
git add second.txt
git commit -q -m "second commit" >/dev/null 2>&1
: > "$COUNT"
t0="$(now_ms)"
PATH="$WS/shim:$PATH" git push -q origin main >"$WS/push1.out" 2>&1
rc=$?
t1="$(now_ms)"
ms=$(( t1 - t0 ))
greps="$(grep -c '^grep ' "$COUNT" || true)"
printf '      clean push: rc=%s  %dms  %s grep calls\n' "$rc" "$ms" "$greps"
if [ "$rc" -eq 0 ]; then ok "clean push is ALLOWED"; else
    bad "clean push was REFUSED (rc=$rc)"; sed -n 1,8p "$WS/push1.out" | sed 's/^/      /'; fi
if [ "$ms" -le "$TIME_BUDGET_MS" ] || [ "$STRICT" != 1 ]; then
    ok "clean push within wall-clock budget (${ms}ms <= ${TIME_BUDGET_MS}ms)"
else
    bad "clean push exceeded wall-clock budget (${ms}ms > ${TIME_BUDGET_MS}ms)"
fi
if [ "$greps" -le "$GREP_BUDGET" ] || [ "$STRICT" != 1 ]; then
    ok "pre-push did a bounded number of greps (${greps} <= ${GREP_BUDGET}; one prefilter, not one per pattern)"
else
    bad "pre-push greps per pattern (${greps} > ${GREP_BUDGET}) — the O(patterns) pass is back"
fi

# --- 3b. pre-push positive control: a secret ADDED in the range blocks ------
AKIA_B="AKIA""5TGB6YHN7UJM8IKO"
printf 'aws_access_key_id = "%s"\n' "$AKIA_B" > cls.txt
git add cls.txt
git commit -q --no-verify -m "range adds a class-shaped credential"
: > "$COUNT"
PATH="$WS/shim:$PATH" git push -q origin main >"$WS/push2.out" 2>&1
rc=$?
gitlog="$(grep -c '^git log' "$COUNT" || true)"
if [ "$rc" -ne 0 ]; then ok "push ADDS a class-shaped credential is REFUSED"; else
    bad "a class-shaped credential added in the range was ALLOWED"; fi
if grep -q 'SECRET-CLASS' "$WS/push2.out"; then ok "  refusal is attributed to the class scan"; else
    bad "  refusal is not attributed to the class scan"; fi
if grep -q 'sha256/12=' "$WS/push2.out"; then ok "  push finding carries a sha256/12 fingerprint"; else
    bad "  push finding has no fingerprint"; fi
if grep -q "$AKIA_B" "$WS/push2.out"; then
    bad "  the matched VALUE appears in the push refusal"; else
    ok "  matched value withheld from the push refusal"; fi


# --- cleanup / verdict ------------------------------------------------------
[ -z "${CRED_HOOKPERF_WS:-}" ] && rm -rf "$WS"
printf '\nhookperf: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
