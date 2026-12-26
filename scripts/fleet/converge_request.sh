#!/usr/bin/env bash
# converge_request.sh — enqueue a converge request for the single-owner drain.
#
# 2026-10-12 (pr/converge-queue): the deploy stampede was N concurrent callers
# of deploy.sh each WAITING on the global lock and then running a FULL converge
# serially. Instead, callers ENQUEUE a request here and return immediately; the
# single owner (converge_drain.sh, fired by converge-queue.timer every 15s)
# coalesces all pending requests and runs at most one converge per distinct
# (playbook + args). Direct deploy.sh stays for the owner / manual use.
#
# Usage: converge_request.sh <playbook.yml> [deploy.sh flags...] [-- extra...]
#   converge_request.sh playbook-market-router.yml --limit node-a
set -eu

QDIR="${CONVERGE_QUEUE_DIR:-$HOME/.hermes/state/converge-queue}"
mkdir -p "$QDIR" "$QDIR/results"

[ "$#" -ge 1 ] || { echo "converge_request: need a playbook (see deploy.sh --help)" >&2; exit 2; }
case "$1" in -*) echo "converge_request: first arg must be the playbook, got '$1'" >&2; exit 2 ;; esac

# The drain uses mapfile: reject line breaks instead of silently splitting argv.
for arg in "$@"; do
  case "$arg" in *$'\n'*|*$'\r'*) echo "converge_request: newline in argument" >&2; exit 2 ;; esac
done
argv=("$@")
if [ -d "$HOME/repos/hermes-orchestration/.git" ]; then
  _default_repo="$HOME/repos/hermes-orchestration"
else
  _default_repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
fi
repo="${HERMES_ORCH_REPO:-$_default_repo}"
for ((i=1; i<${#argv[@]}; i++)); do
  case "${argv[i]}" in
    --) break ;;
    --limit) i=$((i+1)) ;;
    --ref)
      i=$((i+1))
      ref="${argv[i]:-}"
      case "$ref" in ''|-*) echo "converge_request: invalid --ref" >&2; exit 2 ;; esac
      git -C "$repo" rev-parse --verify --end-of-options "${ref}^{commit}" >/dev/null 2>&1 \
        || { echo "converge_request: --ref '$ref' is not a commit" >&2; exit 2; }
      ;;
  esac
done

# Publish only a fully written request: the drain ignores temporary files.
req="$QDIR/$(date +%s%N)-$$.req"
tmp="$(mktemp "$QDIR/.request.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
printf '%s\n' "$@" > "$tmp"
mv -- "$tmp" "$req"
echo "converge_request: queued '$(basename "$1")' ($req); the drain timer will apply it within ~15s"
# NOTE: deliberately NO direct trigger — the 15s debounce timer is the coalescer.
exit 0
