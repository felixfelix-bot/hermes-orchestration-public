#!/usr/bin/env bash
# run_gate.sh — run a verification gate with an HONEST exit code and VOID detection.
#
# Why (Phase P, 2026-09-26): `cmd | tail -4; echo "rc=$?"` captures *tail's*
# status, not the command's — so a red run looks green. And a broken Go module
# cache (GOPATH on a down sshfs mount) produces "no such file or directory" /
# "could not create module cache" output that looks like test failures. This
# wrapper captures the REAL rc, fails closed if Go caches are on a network
# mount, and treats output with no real test signal as VOID (never green).
#
# Usage: run_gate.sh <name> -- <command> [args...]
# Exit: command's rc; 66 = VOID; 78 = precondition failure.
set -euo pipefail

name="${1:?usage: run_gate.sh <name> -- <cmd...>}"; shift
[ "${1:-}" = "--" ] && shift

# Precondition P1/P3: Go caches must be local (never on the sshfs offload mount).
if command -v go >/dev/null 2>&1; then
  for v in GOPATH GOMODCACHE GOCACHE; do
    val="$(go env "$v" 2>/dev/null || true)"
    case "$val" in
      /mnt/*) echo "VOID: $v is on a network mount ($val) — refusing to report green"; exit 78 ;;
    esac
  done
fi

out="$(mktemp)"; trap 'rm -f "$out"' EXIT
set +e
"$@" >"$out" 2>&1
rc=$?
set -e

bytes=$(wc -c <"$out")
# Detect a REAL test/verification signal. The vocabulary is per-runner:
#   Go      — `ok <pkg>` / `--- PASS` / `PASS` / `FAIL` / `--- FAIL`
#   pytest  — a summary line: `N passed[ in Xs]`, `N failed, M passed …`,
#             `N error(s) …` (with or without the `====` decoration pytest adds
#             for a non-`-q` run). `no tests ran` is deliberately NOT a signal.
# A non-zero `sig` is what tells VOID detection below that the runner actually
# ran something; `rc` still carries the honest exit status either way.
ok=$(grep -cE '^(ok[[:space:]]|--- PASS|PASS)' "$out" || true)
fail=$(grep -cE '^(FAIL|--- FAIL)' "$out" || true)
sig=$(grep -cE '(^|[^[:alnum:]_])([0-9]+ (passed|failed|errors?|xfailed|xpassed|skipped)\b)' "$out" || true)
void=0
grep -qE 'no such file or directory|could not create module cache' "$out" && void=1
[ "$bytes" -eq 0 ] && void=1
[ "$ok" -eq 0 ] && [ "$fail" -eq 0 ] && [ "$sig" -eq 0 ] && void=1

echo "gate=$name rc=$rc rc_source=PIPESTATUS0 bytes=$bytes ok=$ok fail=$fail sig=$sig void=$void"
tail -n 50 "$out"

[ "$void" -eq 1 ] && { echo "VOID: no real test signal — NOT green"; exit 66; }
exit "$rc"
