#!/usr/bin/env bash
# lib-sdk-volume-guard.sh — reusable guard for the openwrt/sdk anonymous-VOLUME leak.
#
# WHY: `openwrt/sdk:<target>-<version>` (and any image that declares a build
# path as VOLUME, e.g. /builder) allocates a FRESH anonymous volume on EVERY
# `docker run`. `docker rm -f <container>` does NOT reclaim it — only `--rm` at
# run time or `docker rm -v` does. A build that times out and retries therefore
# leaks one ~1.5 GB volume per attempt (measured 2026-09-20: 6 volumes /
# 8.895 GB from one net4sats-mvp-v2 card).
#
# HOW TO USE (build helper):
#   . "$(dirname "$0")/lib-sdk-volume-guard.sh"
#   sdk_volume_snapshot > "$baseline"
#   sdk_start_detached my-sdk-build openwrt/sdk:mediatek-filogic-v25.12.5   # -d --rm --name
#   docker exec my-sdk-build bash -lc '<build>'; docker cp ... ; sdk_stop my-sdk-build
#   sdk_assert_no_new_dangling_volumes "$baseline" "my-sdk-build" || exit 3
#
# Functions are pure wrappers: no state outside the named container, and every
# cleanup path is idempotent (`|| true`), so they are safe in `trap ... EXIT`.
# Requires: bash 4+, docker in PATH.

# --- observations -----------------------------------------------------------

# All currently-dangling (unreferenced) volume names, sorted, one per line.
sdk_volume_snapshot() {
  docker volume ls -f dangling=true -q 2>/dev/null | sort -u
}

# Volumes present now that were NOT present in the snapshot file $1.
sdk_new_dangling_volumes() {
  local base="${1:?baseline snapshot file required}"
  [ -f "$base" ] || { printf 'sdk guard: baseline %s missing\n' "$base" >&2; return 2; }
  comm -13 "$base" <(sdk_volume_snapshot)
}

# One-line human description of a volume (for the failure report).
sdk_describe_volume() {
  local v="${1:?volume name required}"
  docker volume inspect "$v" \
    --format '  {{.Name}}  labels={{json .Labels}}  created={{.CreatedAt}}  mount={{.Mountpoint}}' \
    2>/dev/null || printf '  %s  (inspect failed)\n' "$v"
}

# --- assertions -------------------------------------------------------------

# 0 = clean, 1 = leaked. Loud on failure: names the volumes and the fix.
sdk_assert_no_new_dangling_volumes() {
  local base="${1:?baseline snapshot file required}"
  local label="${2:-sdk build}"
  local leaked
  leaked="$(sdk_new_dangling_volumes "$base")" || return 2
  [ -n "$leaked" ] || return 0

  printf 'ERROR %s LEAKED %s anonymous docker volume(s) that `docker rm -f` cannot reclaim:\n' \
    "$label" "$(printf '%s\n' "$leaked" | wc -l)" >&2
  while read -r v; do [ -n "$v" ] && sdk_describe_volume "$v" >&2; done <<< "$leaked"
  printf '%s\n' \
    'FIX  the run must use `docker run -d --rm --name ...` (or finish with `docker rm -f -v <ct>`),' \
    '     and the cleanup must sit in a trap so the TIMEOUT path reaches it too.' \
    "REAP docker volume rm $(printf '%s ' $leaked)" >&2
  printf '%s\n' "$leaked"
  return 1
}

# --- container lifecycle ----------------------------------------------------

# sdk_start_detached <name> <image> [extra `docker run` args...]
# Detached + --rm, so any anonymous VOLUME dies with the container no matter how
# the container is later terminated (including `docker kill` from a timeout).
sdk_start_detached() {
  local name="${1:?container name required}"
  local image="${2:?image required}"
  shift 2
  sdk_stop "$name"
  docker run -d --rm --name "$name" "$@" "$image" sleep infinity >/dev/null
}

# Idempotent teardown: container AND its anonymous volumes.
sdk_stop() {
  local name="${1:?container name required}"
  docker rm -f -v "$name" >/dev/null 2>&1 || true
}

# sdk_run_with_timeout <seconds> <name> <image> <in-container bash command>
#
# Runs the command inside a detached, --rm'd SDK container under a hard timeout,
# then tears the container down and ASSERTS that the run leaked nothing.
# Exit: command's rc, 124/137 on timeout, or 3 if a volume leaked.
sdk_run_with_timeout() {
  local secs="${1:?timeout seconds required}"
  local name="${2:?container name required}"
  local image="${3:?image required}"
  local cmd="${4:?in-container command required}"
  local base rc=0
  base="$(mktemp)"
  sdk_volume_snapshot > "$base"

  sdk_start_detached "$name" "$image" || { rm -f "$base"; return 1; }
  timeout --signal=TERM --kill-after=15 "$secs" docker exec -u 0 "$name" bash -lc "$cmd" || rc=$?
  sdk_stop "$name"

  sdk_assert_no_new_dangling_volumes "$base" "sdk_run_with_timeout($name)" >&2 || rc=3
  rm -f "$base"
  return $rc
}

# Library is sourceable and also executable in smoke-test mode:
#   ./lib-sdk-volume-guard.sh            -> prints current dangling volumes
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  sdk_volume_snapshot
fi
