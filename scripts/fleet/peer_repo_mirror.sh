#!/usr/bin/env bash
# peer_repo_mirror.sh — let the worker peers materialize their boards' repos
# without GitHub auth (unblocks O3b / "offload chains to other machines").
#
# WHY: the laptops (node-e/node-g) have no `gh` auth, so `materialize_private_boards`
# leaves HOLLOW repos (empty .git, no commits) — the fit then excluded them and
# the scheduler declined the work. The fix is a **node-a-initiated mirror**:
# copy a real repo onto the local external store (from a node that already has
# it), then rsync it to each peer over the fleet SSH trust. No peer->node-a
# SSH is needed, so the changed-host-key / IPv6-clone blockers don't apply.
#
# Sources are tried in order until one has the repo:
#   * node-f   — the private lanes (llm-routing, merchant-routing, ...)
#   * node-b   — market / firmware / older working trees in /mnt/cw-offload
#
# Idempotent + resumable (`rsync --partial`). Store: /mnt/cw-store/repos/<repo>.
#
# Usage:
#   peer_repo_mirror.sh [--repo NAME]... [--peers "user@host ..."] [--no-push]
# Env overrides: PEER_MIRROR_STORE, PEER_MIRROR_KEY, PEER_MIRROR_PEERS,
#                PEER_MIRROR_REPOS, PEER_MIRROR_node-f, PEER_MIRROR_node-b.
set -uo pipefail
export LC_ALL=C LANG=C

STORE="${PEER_MIRROR_STORE:-/mnt/cw-store/repos}"
KEY="${PEER_MIRROR_KEY:-$HOME/.ssh/id_ed25519}"
KEY_node-b="${PEER_MIRROR_node-b_KEY:-$HOME/.ssh/id_node-b}"
SRC_node-f="${PEER_MIRROR_node-f:-fleet@[fd00:db8::1]}"
SRC_node-f_PATH="${PEER_MIRROR_node-f_PATH:-/home/fleet/repos}"
SRC_node-b="${PEER_MIRROR_node-b:-fleet@192.0.2.2.32}"
SRC_node-b_PATH="${PEER_MIRROR_node-b_PATH:-/mnt/cw-offload}"
PEERS_STR="${PEER_MIRROR_PEERS:-fleet@fd00:db8::1 fleet@fd00:db8::1}"
PEER_HOME="${PEER_MIRROR_PEER_HOME:-/home/fleet}"
REPOS_STR="${PEER_MIRROR_REPOS:-house-keeping llm-routing merchant-routing net4sats-mvp-v2 router-quality hermes-orchestration market}"
PUSH=1

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPOS_STR="$2"; shift 2 ;;
    --peers) PEERS_STR="$2"; shift 2 ;;
    --no-push) PUSH=0; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

_ssh() { ssh -o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=8 -i "$1" "$2" "${@:3}"; }

mkdir -p "$STORE"

ensure_store() {  # $1 = repo
  local r="$1" d="$STORE/$1"
  [ -d "$d/.git" ] && { echo "store: have $r"; return 0; }
  echo "store: fetching $r"
  # try node-f then node-b
  if rsync -aHAX --partial -e "ssh -o BatchMode=yes -o StrictHostKeyChecking=no -i $KEY" \
       "$SRC_node-f:$SRC_node-f_PATH/$r/" "$d/" 2>/dev/null && [ -d "$d/.git" ]; then
    echo "store: $r from node-f"; return 0; fi
  rm -rf "$d"
  if rsync -aHAX --partial -e "ssh -o BatchMode=yes -o StrictHostKeyChecking=no -i $KEY_node-b" \
       "$SRC_node-b:$SRC_node-b_PATH/$r/" "$d/" 2>/dev/null && [ -d "$d/.git" ]; then
    echo "store: $r from node-b"; return 0; fi
  rm -rf "$d"; echo "store: $r UNAVAILABLE from any source" >&2; return 1
}

push_peer() {  # $1 = peer, $2 = repo
  local peer="$1" r="$2" peer_rsync="$1"
  # rsync parses "host:path" and splits at the FIRST colon, so a bare IPv6
  # literal must be bracketed for the rsync destination; ssh uses the raw form.
  case "${peer#*@}" in *:*) peer_rsync="${peer%@*}@[${peer#*@}]" ;; esac
  for _ in 1 2 3 4 5 6; do
    if rsync -aHAX --delete --partial --inplace \
         -e "ssh -o BatchMode=yes -o StrictHostKeyChecking=no -i $KEY" \
         "$STORE/$r/" "$peer_rsync:$PEER_HOME/repos/$r/" 2>>/tmp/peer_repo_mirror.log; then
      _ssh "$KEY" "$peer" "python3 ~/.hermes/scripts/fleet_fit_build.py" \
           >>/tmp/peer_repo_mirror.log 2>&1 || true
      echo "peer: $peer <- $r"; return 0
    fi
    sleep 5
  done
  echo "peer: $peer <- $r FAILED (see /tmp/peer_repo_mirror.log)" >&2; return 1
}

rc=0
for r in $REPOS_STR; do
  ensure_store "$r" || { rc=1; continue; }
  if [ "$PUSH" = 1 ]; then
    for peer in $PEERS_STR; do push_peer "$peer" "$r" || rc=1; done
  fi
done
exit "$rc"
