#!/usr/bin/env bash
# broadcast_freeze.sh [--clear] — set/clear the dispatch freeze marker on EVERY
# fleet node.
#
# The freeze marker (~/.hermes/bot/.dispatch_frozen) is read by dispatch-gate.sh
# on the node it lives on, so a host-local freeze does not stop other nodes from
# dispatching. This propagates it fleet-wide. See docs/PLAN-cron-script-first.md.
#
# Usage: broadcast_freeze.sh            # freeze the fleet
#        broadcast_freeze.sh --clear    # lift the freeze fleet-wide
set -uo pipefail

CLEAR=0
[ "${1:-}" = "--clear" ] && CLEAR=1

_apply() {  # $1 = label
  if [ "$CLEAR" = 1 ]; then
    rm -f "$HOME/.hermes/bot/.dispatch_frozen"
    echo "$1: cleared"
  else
    mkdir -p "$HOME/.hermes/bot"
    : > "$HOME/.hermes/bot/.dispatch_frozen"
    echo "$1: frozen"
  fi
}

# Local (controller) node.
_apply "$(hostname)"

RCMD="mkdir -p ~/.hermes/bot; if [ $CLEAR = 1 ]; then rm -f ~/.hermes/bot/.dispatch_frozen; echo cleared; else : > ~/.hermes/bot/.dispatch_frozen; echo frozen; fi"

_remote() {  # $1=label  then ssh target + options
  local label="$1"; shift
  ssh -o BatchMode=yes -o ConnectTimeout=8 -o StrictHostKeyChecking=accept-new "$@" "$RCMD" 2>&1 \
    | tail -1 | sed "s/^/$label: /"
}

# Local mesh nodes (node-b uses the fleet_manager key; laptops use the fleet key).
_remote "node-b"  -i "$HOME/.ssh/id_node-b"      fleet@192.0.2.2.32
_remote "node-f"  -i "$HOME/.ssh/id_ed25519"   fleet@node-f
_remote "node-e"  -i "$HOME/.ssh/id_ed25519"   fleet@node-e
_remote "node-g"  -i "$HOME/.ssh/id_ed25519"   fleet@node-g

# VPS nodes (debian user, fleet key).
_remote "node-c" -i "$HOME/.ssh/id_hermes_vps" debian@203.0.113.128.219
_remote "node-d" -i "$HOME/.ssh/id_hermes_vps" debian@203.0.113.128.51

