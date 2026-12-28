#!/usr/bin/env bash
# assert-no-dangling-sdk-volumes.sh — post-build guard for the openwrt/sdk
# anonymous-VOLUME leak.
#
# Run this AFTER any `openwrt/sdk:*` build (or any container run of an image
# that declares a VOLUME). It fails loudly when the build left anonymous
# volumes behind — the leak is silent otherwise, because the container is gone
# and `docker ps -a` looks clean.
#
#   ./assert-no-dangling-sdk-volumes.sh                  # any dangling volume = fail
#   ./assert-no-dangling-sdk-volumes.sh --baseline /tmp/vols.txt   # only NEW ones = fail
#   ./assert-no-dangling-sdk-volumes.sh --json           # machine-readable
#
# Exit: 0 clean, 1 leaked, 2 usage/environment error.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib-sdk-volume-guard.sh
. "$HERE/lib-sdk-volume-guard.sh"

BASELINE=""
JSON=0
LABEL="sdk build"

while [ $# -gt 0 ]; do
  case "$1" in
    --baseline) BASELINE="${2:?--baseline needs a file}"; shift 2 ;;
    --json) JSON=1; shift ;;
    --label) LABEL="${2:?--label needs a value}"; shift 2 ;;
    -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
    *) printf 'unknown arg: %s\n' "$1" >&2; exit 2 ;;
  esac
done

command -v docker >/dev/null 2>&1 || { printf 'assert-no-dangling-sdk-volumes: docker not found\n' >&2; exit 2; }
docker info >/dev/null 2>&1 || { printf 'assert-no-dangling-sdk-volumes: docker daemon unreachable\n' >&2; exit 2; }

now="$(sdk_volume_snapshot)"
if [ -n "$BASELINE" ]; then
  [ -f "$BASELINE" ] || { printf 'assert-no-dangling-sdk-volumes: baseline %s missing\n' "$BASELINE" >&2; exit 2; }
  # grep -Fxv/-Fxf instead of comm: comm needs two real files, and a baseline
  # arriving on stdin cannot be one of them.
  offenders="$(printf '%s\n' "$now" | grep -v '^$' | grep -Fxv -f <(grep -v '^$' "$BASELINE") || true)"
  preexisting="$(printf '%s\n' "$now" | grep -v '^$' | grep -Fxf <(grep -v '^$' "$BASELINE") || true)"
else
  offenders="$now"
  preexisting=""
fi

if [ "$JSON" = 1 ]; then
  printf '{"label":"%s","baseline":"%s","offenders":[%s],"preexisting":[%s],"clean":%s}\n' \
    "$LABEL" "$BASELINE" \
    "$(printf '%s' "$offenders" | sed '/^$/d;s/.*/"&"/' | paste -sd, -)" \
    "$(printf '%s' "$preexisting" | sed '/^$/d;s/.*/"&"/' | paste -sd, -)" \
    "$([ -z "$offenders" ] && printf true || printf false)"
else
  [ -n "$preexisting" ] && printf 'note: %s pre-existing dangling volume(s) (not counted as this run '\''s leak)\n' \
    "$(printf '%s\n' "$preexisting" | wc -l)"
  if [ -n "$BASELINE" ]; then
    printf 'checked: baseline=%s (%s volume(s) at snapshot time)\n' "$BASELINE" "$(awk '/./{n++} END{print n+0}' "$BASELINE")"
  else
    printf 'checked: all dangling volumes\n'
  fi
fi

if [ -n "$offenders" ]; then
  [ "$JSON" = 1 ] || {
    printf 'ERROR %s left %s unreferenced anonymous volume(s):\n' "$LABEL" "$(printf '%s\n' "$offenders" | wc -l)" >&2
    while read -r v; do [ -n "$v" ] && sdk_describe_volume "$v" >&2; done <<< "$offenders"
    printf '%s\n' \
      'CAUSE  the image declares a VOLUME (openwrt/sdk: /builder). `docker rm -f` does NOT remove it.' \
      'FIX    docker run -d --rm --name <ct> <image>   (or `docker rm -f -v <ct>` on every exit path,' \
      '       including the timeout path — see scripts/ops/openwrt-sdk/)' \
      "REAP   docker volume rm $(printf '%s ' $offenders)" >&2
  }
  exit 1
fi

[ "$JSON" = 1 ] || printf 'OK: no leaked anonymous volumes\n'
exit 0
