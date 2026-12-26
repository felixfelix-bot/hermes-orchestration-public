#!/usr/bin/env bash
# install_ci.sh — drop a GitHub Actions workflow into repos.
#
# D-128: public repos use Actions; private/ngit also use the local pre-push gate.
# §19: EVERY repo additionally gets a `secret-scan` job (gitleaks) on push +
# pull_request, so a leaked key fails CI before merge even in private repos.
# SAFETY (D-132): never clobber an existing .github/workflows/ci.yml — existing
# CI is owned by its repo; only add the template where none exists.
#
# Usage:
#   install_ci.sh <repo> [<repo> ...]        # add if missing (non-destructive)
#   install_ci.sh --all                      # every registered repo
#   install_ci.sh --all-public               # every public repo
#   install_ci.sh --list [--all|--all-public]# report what lacks CI (no writes)
#   install_ci.sh --dry-run [--all|--all-public]
set -uo pipefail

REG="${HERMES_HOME:-$HOME/.hermes}/bot/repo_registry.json"
DRY=0

_repos() {  # $1 = "all" | "public"
  python3 - "$REG" "$1" <<'PY'
import json, sys
try:
    reg = json.load(open(sys.argv[1]))
except Exception:
    reg = {}
want = sys.argv[2]
for name, v in (reg.get("repos") or {}).items():
    if want == "public" and v.get("visibility") != "public":
        continue
    p = v.get("path", "")
    if p:
        print(p)
PY
}

steps_for() {
  local repo="$1"
  local py node go rust cmake
  py=$(find "$repo" -maxdepth 2 \( -name pyproject.toml -o -name pytest.ini \) -not -path '*/.git/*' -not -path '*/node_modules/*' 2>/dev/null | head -1)
  node=$(find "$repo" -maxdepth 3 -name package.json -not -path '*/.git/*' -not -path '*/node_modules/*' 2>/dev/null | head -1)
  go=$(find "$repo" -maxdepth 3 -name go.mod -not -path '*/.git/*' 2>/dev/null | head -1)
  rust=$(find "$repo" -maxdepth 3 -name Cargo.toml -not -path '*/.git/*' 2>/dev/null | head -1)
  cmake=$(find "$repo" -maxdepth 2 \( -name CMakeLists.txt -o -name Makefile \) -not -path '*/.git/*' 2>/dev/null | head -1)
  if [ -n "$py" ] || ls "$repo"/*.py >/dev/null 2>&1; then
    printf '%s' $'      - run: pip install -e . pytest pytest-cov 2>/dev/null || pip install pytest pytest-cov\n      - run: pytest -q --cov=. --cov-report=term'
  elif [ -n "$node" ]; then
    printf '%s' $'      - run: npm ci || npm install\n      - run: npm test --if-present'
  elif [ -n "$go" ]; then
    printf '%s' $'      - run: go test ./...'
  elif [ -n "$rust" ]; then
    printf '%s' $'      - run: cargo test --all'
  elif [ -n "$cmake" ]; then
    printf '%s' $'      - run: sudo apt-get update && sudo apt-get install -y build-essential cmake\n      - run: cmake -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build -j || make -C . test'
  else
    printf ''
  fi
}

write_ci() {
  local repo="$1"; [ -d "$repo/.git" ] || return 0
  local wf="$repo/.github/workflows"
  if [ -f "$wf/ci.yml" ]; then
    echo "[ci] $repo: existing ci.yml — skipped (non-destructive)"; return 0
  fi
  local steps; steps="$(steps_for "$repo")"
  [ -z "$steps" ] && echo "[ci] $repo: no known language — secret-scan only"
  if [ "$DRY" = 1 ]; then
    echo "[ci] $repo: WOULD write .github/workflows/ci.yml"; return 0
  fi
  mkdir -p "$wf"
  cat > "$wf/ci.yml" <<EOF
name: CI
on: [push, pull_request]
jobs:
  secret-scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - name: gitleaks
        uses: gitleaks/gitleaks-action@v2
        env:
          GITHUB_TOKEN: \${{ secrets.GITHUB_TOKEN }}
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        if: hashFiles('pyproject.toml','pytest.ini') != ''
        with: { python-version: '3.12' }
      - uses: actions/setup-node@v4
        if: hashFiles('package.json') != ''
        with: { node-version: '20' }
$steps
EOF
  echo "[ci] $repo: wrote .github/workflows/ci.yml (secret-scan + tests)"
}

MODE="all"
LIST=0
case "${1:-}" in
  --list)     LIST=1; shift || true ;;
  --dry-run)  DRY=1;  shift || true ;;
esac
case "${1:-}" in
  --all)        MODE="all";     shift || true ;;
  --all-public) MODE="public";  shift || true ;;
  "")           MODE="" ;;
  *)            MODE="" ;;   # explicit repo args
esac

if [ "$LIST" = 1 ]; then
  while read -r r; do
    [ -n "$r" ] || continue
    [ -f "$r/.github/workflows/ci.yml" ] && continue
    [ -z "$(steps_for "$r")" ] && { echo "[ci] $r: missing CI (secret-scan only)"; continue; }
    echo "[ci] $r: missing CI"
  done < <(_repos "${MODE:-all}")
  exit 0
fi

if [ -n "$MODE" ]; then
  while read -r r; do [ -n "$r" ] && write_ci "$r"; done < <(_repos "$MODE")
else
  for r in "$@"; do write_ci "$r"; done
fi
