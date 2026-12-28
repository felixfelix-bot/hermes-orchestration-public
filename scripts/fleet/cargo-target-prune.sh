#!/usr/bin/env bash
# Delete per-worktree cargo target dirs untouched for N days (default 14).
# Usage: cargo-target-prune.sh [days]
set -euo pipefail
root="${CARGO_TARGET_ROOT:-/data/targets}"
days="${1:-14}"
[ -d "$root" ] || exit 0
find "$root" -mindepth 1 -maxdepth 1 -type d -mtime +"$days" -print -exec rm -rf {} +
