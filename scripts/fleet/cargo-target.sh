#!/usr/bin/env bash
# Run a build command with a per-worktree Cargo target dir.
#
# The treadmill writer is worktrees/*/target. A single shared target dir
# serializes concurrent builds, so this gives each checkout its own directory
# under /data/targets (or CARGO_TARGET_ROOT). If CARGO_TARGET_DIR is already
# set, it is respected.
#
# Usage: cargo-target.sh cargo test
set -euo pipefail
[ "$#" -ge 1 ] || { echo "usage: $0 <command> [args...]" >&2; exit 2; }

if [ -z "${CARGO_TARGET_DIR:-}" ]; then
  root="${CARGO_TARGET_ROOT:-/data/targets}"
  if [ -n "${CARGO_TARGET_ROOT:-}" ]; then
    mkdir -p "$root" || exit 2
  elif [ ! -d "$root" ]; then
    if [ -d /data ]; then
      echo "cargo-target: $root is missing; create it with: sudo install -d -o $(id -u) -g $(id -g) $root" >&2
      exit 2
    fi
    root="$HOME/.cache/cargo-targets"
  fi
  name="$(basename "$PWD")"
  export CARGO_TARGET_DIR="$root/$name"
  mkdir -p "$CARGO_TARGET_DIR"
fi
echo "CARGO_TARGET_DIR=$CARGO_TARGET_DIR" >&2
exec "$@"
