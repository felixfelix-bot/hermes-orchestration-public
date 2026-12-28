#!/usr/bin/env bash
# sdk-volume-lint: ignore-file
# (this suite EMBEDS the leaking `docker run`/`docker rm` pattern as a heredoc
#  fixture on purpose — T1/T2/T3 prove the lint and the guard CATCH it. The
#  marker keeps a naive `lint-sdk-docker-run.sh` sweep over the tree clean.)
#
# test-sdk-volume-leak.sh — TDD suite for the openwrt/sdk anonymous-VOLUME leak.
#
# The bug (measured 2026-09-20, CobradorWave): images like
#   openwrt/sdk:mediatek-filogic-v25.12.5
# declare a path (/builder) as a VOLUME. Every `docker run` of such an image
# allocates a FRESH anonymous volume (copy-on-write of that path, ~1.5 GB once
# a build has written into it) and `docker rm -f <container>` does NOT reclaim
# it. Only `--rm` at run time or `docker rm -v` does. Six timed-out/retried
# runs of one card leaked six volumes / 8.895 GB.
#
# Coverage:
#   T1  static lint flags `docker run -d` without --rm  (no docker needed)
#   T2  static lint passes a --rm'd / -v-cleaned helper
#   T3  the leak is REAL: reproduce it, and the guard must fail loudly on it
#   T4  the guard goes quiet again once the volume is gone
#   T5  lib sdk_run_with_timeout leaves zero new dangling volumes (happy path)
#   T6  ... and zero on the TIMEOUT path (the path that actually leaked)
#
# T3-T6 need docker + the SDK image. They SKIP (not fail) when the image is
# absent, so the suite stays runnable on a box that has never pulled it.
#
# Usage: ./test-sdk-volume-leak.sh [--image openwrt/sdk:<tag>]
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${IMAGE:-openwrt/sdk:x86-64-v25.12.5}"
LINT="$HERE/lint-sdk-docker-run.sh"
GUARD="$HERE/assert-no-dangling-sdk-volumes.sh"
LIB="$HERE/lib-sdk-volume-guard.sh"

while [ $# -gt 0 ]; do
  case "$1" in
    --image) IMAGE="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

PASS=0; FAIL=0; SKIP=0
ok()   { printf 'PASS  %s\n' "$1"; PASS=$((PASS+1)); }
bad()  { printf 'FAIL  %s\n' "$1"; FAIL=$((FAIL+1)); }
skip() { printf 'SKIP  %s\n' "$1"; SKIP=$((SKIP+1)); }
hr()   { printf -- '---- %s\n' "$1"; }

TMP="$(mktemp -d)"
cleanup() {
  docker rm -f -v leakprobe-$$ t5-helper-$$ t6-timeout-$$ >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
trap cleanup EXIT

# ---------------------------------------------------------------- T1 / T2
hr "static lint"
mkdir -p "$TMP/fx"
cat > "$TMP/fx/bad-helper.sh" <<'EOF'
#!/bin/sh
set -eu
CT=sdk-build
docker rm -f "$CT" >/dev/null 2>&1 || true
docker run -d --name "$CT" openwrt/sdk:mediatek-filogic-v25.12.5 sleep infinity >/dev/null
docker exec "$CT" bash -lc 'cd /builder && make defconfig'
docker rm -f "$CT" >/dev/null 2>&1 || true
EOF
cat > "$TMP/fx/good-helper.sh" <<'EOF'
#!/bin/sh
set -eu
CT=sdk-build
docker run -d --rm --name "$CT" openwrt/sdk:mediatek-filogic-v25.12.5 sleep infinity >/dev/null
docker exec "$CT" bash -lc 'cd /builder && make defconfig'
trap 'docker rm -f -v "$CT" >/dev/null 2>&1 || true' EXIT
EOF
cat > "$TMP/fx/prose-doc.md" <<'EOF'
Run `docker run -d --name ct openwrt/sdk:x sleep infinity` only with --rm.
printf '  /builder is a VOLUME; `docker rm -f` cannot reclaim it.\n'
EOF

[ -x "$LINT" ] || { bad "T1 lint script exists and is executable ($LINT)"; bad "T2 lint clean helper"; }
if [ -x "$LINT" ]; then
  out="$("$LINT" "$TMP/fx/bad-helper.sh" 2>&1)"; rc=$?
  if [ "$rc" -ne 0 ] && printf '%s' "$out" | grep -q 'bad-helper.sh'; then
    ok "T1 lint flags detached docker run without --rm (rc=$rc)"
    printf '%s\n' "$out" | sed 's/^/      | /'
  else
    bad "T1 lint should fail on a detached non---rm run (rc=$rc)"; printf '%s\n' "$out" | sed 's/^/      | /'
  fi
  if "$LINT" "$TMP/fx/good-helper.sh" >/dev/null 2>&1; then
    ok "T2 lint passes a --rm / docker rm -v helper"
  else
    bad "T2 lint false-positive on a safe helper"
  fi
  if "$LINT" "$TMP/fx/prose-doc.md" >/dev/null 2>&1; then
    ok "T2b lint ignores prose in backticks / messages quoting the pattern"
  else
    bad "T2b lint false-positive on documentation prose"
  fi
fi

# ---------------------------------------------------------------- T7 (tree lint)
# Regression guard: the recipe that leaked lives in a skill script. Any shell
# script in this repo (scripts/, vendored skills/) must stay lint-clean.
hr "tree lint (shell scripts in repo)"
REPO_ROOT="$(cd "$HERE/../../.." && pwd)"
if [ -x "$LINT" ]; then
  # exclude this suite: it EMBEDS the bad pattern as a heredoc fixture on purpose.
  mapfile -t tree_scripts < <(find "$REPO_ROOT/scripts" "$REPO_ROOT/state" -name '*.sh' -type f \
    ! -name 'test-*.sh' 2>/dev/null)
  if [ "${#tree_scripts[@]}" -eq 0 ]; then
    skip "T7 no shell scripts found under $REPO_ROOT/{scripts,state}"
  else
    tout="$("$LINT" "${tree_scripts[@]}" 2>&1)"; trc=$?
    if [ "$trc" -eq 0 ]; then
      ok "T7 ${#tree_scripts[@]} repo shell script(s) lint-clean"
    else
      bad "T7 repo shell scripts contain the leak pattern"
      printf '%s\n' "$tout" | grep -E 'R1 |R2 ' | head -10 | sed 's/^/      | /'
    fi
  fi
else
  skip "T7 lint script missing"
fi

# ---------------------------------------------------------------- docker prereq
HAVE_DOCKER=0
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  if docker image inspect "$IMAGE" >/dev/null 2>&1; then HAVE_DOCKER=1; else
    skip "T3-T6: image $IMAGE not present locally (docker pull it to run the live half)"
  fi
else
  skip "T3-T6: docker not available"
fi

if [ "$HAVE_DOCKER" = 1 ]; then
  # -------------------------------------------------------------- T3 / T4
  hr "live: reproduce the leak, guard must catch it"
  base="$(mktemp)"; "$LIB" >/dev/null 2>&1 || true
  # shellcheck disable=SC1090
  . "$LIB"
  sdk_volume_snapshot > "$base"
  docker rm -f "leakprobe-$$" >/dev/null 2>&1 || true
  docker run -d --name "leakprobe-$$" "$IMAGE" sleep infinity >/dev/null
  # write into the volume so it looks like a real (post-build) leak
  docker exec "leakprobe-$$" sh -c 'mkdir -p /builder/staging_dir && dd if=/dev/zero of=/builder/staging_dir/blob bs=1M count=4 >/dev/null 2>&1' || true
  docker rm -f "leakprobe-$$" >/dev/null 2>&1 || true
  leaked="$(sdk_new_dangling_volumes "$base")"
  if [ -n "$leaked" ]; then
    ok "T3 leak reproduced: docker rm -f left $(printf '%s\n' "$leaked" | grep -c .) dangling anonymous volume(s)"
  else
    bad "T3 could not reproduce the leak (docker rm -f reaped the volume?) — test assumption broken"
  fi
  gout="$("$GUARD" --baseline "$base" 2>&1)"; grc=$?
  if [ "$grc" -eq 1 ] && printf '%s' "$gout" | grep -q 'CAUSE'; then
    ok "T3 guard exits 1 recommending --rm/docker rm -v (rc=$grc)"
    printf '%s\n' "$gout" | sed 's/^/      | /'
  else
    bad "T3 guard should exit 1 with a remediation on a poisoned volume (rc=$grc)"
    printf '%s\n' "$gout" | sed 's/^/      | /'
  fi

  # clean the leak exactly the way the fix prescribes, then re-check
  printf '%s\n' "$leaked" | while read -r v; do [ -n "$v" ] && docker volume rm "$v" >/dev/null 2>&1 || true; done
  if "$GUARD" --baseline "$base" >/dev/null 2>&1; then
    ok "T4 guard is quiet again after the volume is removed"
  else
    bad "T4 guard still fails after cleanup"
  fi

  # -------------------------------------------------------------- T5 / T6
  hr "live: helper cleanup paths"
  sdk_volume_snapshot > "$TMP/base5"
  sdk_run_with_timeout 120 "t5-helper-$$" "$IMAGE" \
    'mkdir -p /builder/staging_dir && echo hello > /builder/staging_dir/out.txt && echo BUILD_OK' >"$TMP/t5.log" 2>&1
  rc=$?
  if [ "$rc" -eq 0 ] && grep -q BUILD_OK "$TMP/t5.log"; then
    ok "T5 helper ran the in-container build command (rc=0)"
  else
    bad "T5 helper run failed (rc=$rc)"; tail -20 "$TMP/t5.log" | sed 's/^/      | /'
  fi
  new5="$(sdk_new_dangling_volumes "$TMP/base5")"
  if [ -z "$new5" ]; then
    ok "T5 no new dangling volumes after a helper run"
  else
    bad "T5 helper leaked: $new5"
  fi
  if docker ps -a --format '{{.Names}}' | grep -qx "t5-helper-$$"; then
    bad "T5 helper left the container behind"
  else
    ok "T5 container reaped too"
  fi

  sdk_volume_snapshot > "$TMP/base6"
  sdk_run_with_timeout 5 "t6-timeout-$$" "$IMAGE" \
    'mkdir -p /builder/staging_dir && dd if=/dev/zero of=/builder/staging_dir/blob bs=1M count=4 >/dev/null 2>&1; sleep 600' >"$TMP/t6.log" 2>&1
  rc=$?
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
    ok "T6 TIMEOUT path exercised (rc=$rc)"
  else
    bad "T6 expected a timeout rc (124/137), got $rc"
  fi
  new6="$(sdk_new_dangling_volumes "$TMP/base6")"
  if [ -z "$new6" ]; then
    ok "T6 no new dangling volumes after the TIMEOUT path — this is the regression the card exists for"
  else
    bad "T6 timeout path leaked: $new6"
  fi
  docker volume ls -f dangling=true -q | sed 's/^/      remaining-dangling | /' || true
fi

hr "summary"
printf 'pass=%d fail=%d skip=%d\n' "$PASS" "$FAIL" "$SKIP"
[ "$FAIL" -eq 0 ] || exit 1
exit 0
