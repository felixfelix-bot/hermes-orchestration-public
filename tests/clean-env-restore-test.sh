#!/usr/bin/env bash
# Clean-env test for scripts/restore.sh.
#
# "Clean env" = the *committed* tree exported with `git archive` into a scratch
# dir with no .git and none of the live host's untracked/dirty files. This is
# what a bare-metal restore actually starts from, so it is the only environment
# that catches "works on my host" breakage such as a role that exists on disk
# but was never committed (git cannot track empty directories).
#
# Offline: the --clone checks clone from the local checkout, no network needed.
#
# Usage:  bash tests/clean-env-restore-test.sh
# Env:    RESTORE_TEST_SCRATCH=<dir>   reuse a specific scratch dir
#         KEEP=1                       keep the scratch dir (default: remove)
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ANSIBLE_DIR="$(dirname "$(command -v ansible-playbook 2>/dev/null || echo /nonexistent/ansible-playbook)")"

if [ -n "${RESTORE_TEST_SCRATCH:-}" ]; then
  SCRATCH="$RESTORE_TEST_SCRATCH"
  rm -rf "$SCRATCH"
else
  command -v mktemp >/dev/null || { echo "mktemp not found" >&2; exit 99; }
  mkdir -p "$HOME/worktrees" 2>/dev/null || true
  SCRATCH="$(mktemp -d "$HOME/worktrees/restore-cleanenv.XXXXXX" 2>/dev/null || mktemp -d)"
fi
mkdir -p "$SCRATCH" || exit 99
case "$SCRATCH" in /|"$HOME"|"$REPO") echo "refusing unsafe scratch dir: $SCRATCH" >&2; exit 99 ;; esac
trap '[ "${KEEP:-0}" = 1 ] || rm -rf "$SCRATCH"' EXIT

TREE="$SCRATCH/tree"
LOG="$SCRATCH/clean-env-test.log"
: > "$LOG"
npass=0; nfail=0

run() { # run <name> <expected_exit> <must_contain|-> <cmd...>
  local name="$1" want="$2" needle="$3"; shift 3
  local out rc ok=1
  out="$("$@" 2>&1)"; rc=$?
  [ "$rc" = "$want" ] || ok=0
  [ "$needle" = "-" ] || grep -qF -- "$needle" <<<"$out" || ok=0
  if [ "$ok" = 1 ]; then
    npass=$((npass+1)); printf 'PASS  %s (exit=%s)\n' "$name" "$rc"
  else
    nfail=$((nfail+1)); printf 'FAIL  %s (exit=%s, want %s, needle=%q)\n' "$name" "$rc" "$want" "$needle"
    sed 's/^/        | /' <<<"$out" | tail -8
  fi
  { echo "===== $name (exit=$rc) ====="; echo "$out"; } >> "$LOG"
}

echo "== exporting committed HEAD into a clean env =="
mkdir -p "$TREE"
git -C "$REPO" archive HEAD | tar -x -C "$TREE" || { echo "git archive failed" >&2; exit 98; }
echo "   repo         : $REPO"
echo "   HEAD         : $(git -C "$REPO" rev-parse --short HEAD)"
echo "   exported     : $(find "$TREE" -type f | wc -l) files ($(du -sh "$TREE" | cut -f1))"
echo "   .git present : $([ -e "$TREE/.git" ] && echo 'YES (NOT clean)' || echo no)"
echo "   scratch      : $SCRATCH"
echo "   log          : $LOG"
echo

echo "== role/playbook parity (the class of bug a clone exposes) =="
missing=0
while read -r r; do
  [ -n "$r" ] || continue
  if [ -d "$TREE/roles/$r" ]; then
    printf 'ok    role %s present in export\n' "$r"
  else
    printf 'MISSING role %s referenced by playbook.yml but absent from the export\n' "$r"
    missing=$((missing+1))
  fi
done < <(sed -n '/^  roles:/,$p' "$TREE/playbook.yml" | grep -E '^[[:space:]]+-[[:space:]]*[0-9]' | sed 's/^[[:space:]]*-[[:space:]]*//')
if [ "$missing" -eq 0 ]; then npass=$((npass+1)); echo "PASS  playbook roles all present in clean export"
else nfail=$((nfail+1)); echo "FAIL  $missing playbook role(s) missing from clean export"; fi
echo

echo "== ansible unavailable to this environment? using: $ANSIBLE_DIR"
# A PATH without the ansible bin dir, so the guard can be exercised for real.
NOANS="$SCRATCH/no-ansible-bin"; mkdir -p "$NOANS"

cd "$TREE" || exit 98
echo "== clean-tree tests (no .git, nothing from the live host) =="
run "bash -n syntax"            0 -                    bash -n scripts/restore.sh
run "--help"                    0 "--clone"            bash scripts/restore.sh --help
run "manager --check"           0 "Restore complete"   bash scripts/restore.sh --check
run "worker --worker --check"   0 "Restore complete"   bash scripts/restore.sh --worker --check
run "unknown arg"               1 "Unknown arg"        bash scripts/restore.sh --bogus
run "--clone without value"     1 "--clone requires"   bash scripts/restore.sh --clone
run "--dest without value"      1 "--dest requires"    bash scripts/restore.sh --dest
echo

echo "== failure guards =="
run "ansible-playbook absent"   1 "ansible-playbook not found" \
    env PATH="$NOANS" /bin/bash scripts/restore.sh --check

BROKEN="$SCRATCH/broken"; mkdir -p "$BROKEN/scripts"
cp scripts/restore.sh "$BROKEN/scripts/restore.sh"
run "missing inventory/playbook" 1 "Missing inventory.ini" \
    bash "$BROKEN/scripts/restore.sh" --check
echo

echo "== --clone end-to-end (real clone, then ansible --check from the clone) =="
DEST="$SCRATCH/dest"
run "clone + manager --check"   0 "Restore complete" \
    bash scripts/restore.sh --clone "file://$REPO" --dest "$DEST" --check
echo "   clone landed : $([ -d "$DEST/.git" ] && echo yes || echo NO)  files=$(find "$DEST" -type f -not -path '*/.git/*' | wc -l)"
echo "   clone HEAD   : $(git -C "$DEST" rev-parse --short HEAD 2>&1)"
run "clone into existing dest"  0 "already present" \
    bash scripts/restore.sh --clone "file://$REPO" --dest "$DEST" --check
echo

echo "=============================================="
echo "clean-env restore test: PASS=$npass FAIL=$nfail"
echo "log: $LOG"
echo "=============================================="
[ "$nfail" -eq 0 ] || exit 1
