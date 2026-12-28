#!/bin/sh
# Runs ON THE PEER. Deploys the sidecar to a labgrid router place and drives it.
#
# Deliberately a standalone file rather than a heredoc piped into `ssh bash -s`:
# the script itself invokes ssh and scp, and those consume the same stdin the
# heredoc is delivered on, which silently truncated the run and swallowed every
# line of output. Shipping a file removes stdin from the equation entirely.
#
# Usage (on the peer): sh spilman-peer-verify-remote.sh <router-ip> <binary> <frames> <expected>
set -u

ROUTER=$1
BINARY=$2
FRAMES=$3
EXPECT=$4
RD=/tmp/peer-verify
fail=0

ok()  { printf '  ok   %s\n' "$*"; }
bad() { printf '  FAIL %s\n' "$*"; fail=$((fail + 1)); }

printf '=== on %s, targeting %s ===\n' "$(hostname)" "$ROUTER"

ssh -o BatchMode=yes -o ConnectTimeout=8 "root@$ROUTER" "mkdir -p $RD && chmod 700 $RD" \
    || { echo "  FAIL cannot reach $ROUTER"; exit 1; }
ok "peer reached the router over its own network path"

# BusyBox has pgrep but no pkill, and the binary runs as ./<name>, so an
# absolute-path pattern would match nothing.
ssh -o BatchMode=yes "root@$ROUTER" \
    "for p in \$(pgrep -f '[t]ollgate-spilman-sidecar'); do kill \$p 2>/dev/null; done; sleep 0.4" 2>/dev/null

scp -O -q -o BatchMode=yes "$BINARY" "root@$ROUTER:$RD/tollgate-spilman-sidecar" \
    || { echo "  FAIL peer->router scp failed"; exit 1; }
RSHA=$(ssh -o BatchMode=yes "root@$ROUTER" "sha256sum $RD/tollgate-spilman-sidecar" | cut -d' ' -f1)
ok "peer deployed the artifact (remote sha ${RSHA%????????????????????????????????????????????????})"

ssh -o BatchMode=yes "root@$ROUTER" \
    "cd $RD && setsid ./tollgate-spilman-sidecar --socket $RD/s.sock >$RD/log 2>&1 & \
     for i in 1 2 3 4 5 6 7 8 9 10; do [ -S $RD/s.sock ] && break; sleep 0.2 2>/dev/null || sleep 1; done; \
     test -S $RD/s.sock && echo BOUND" \
    >/tmp/pv-start.txt 2>&1
if grep -q BOUND /tmp/pv-start.txt; then
    ok "peer started the sidecar on the router"
else
    bad "peer could not start the sidecar"
    cat /tmp/pv-start.txt
    exit 1
fi

n=0
grep '^{' "$FRAMES" > /tmp/pv-frames.txt
# `ssh -n` is NOT optional. Without it the ssh inside this loop inherits the
# loop's stdin — /tmp/pv-frames.txt — and swallows the remaining frames, so only
# the first case runs and the rest are silently skipped. That produced a green
# run with three quiet omissions; the fix is the flag, and the per-case FAIL
# below is what surfaces it if it ever regresses.
while IFS= read -r frame; do
    n=$((n + 1))
    out=$(ssh -n -o BatchMode=yes "root@$ROUTER" \
        "printf '%s\n' '$frame' | socat -t 10 - UNIX-CONNECT:$RD/s.sock" 2>/dev/null)
    case $n in
        1)
            ch=$(printf '%s' "$out" | sed -n 's/.*"channel_id":"\([^"]*\)".*/\1/p')
            if [ "$ch" = "$EXPECT" ]; then
                ok "golden: channel_id matches the pinned vector (seen from the peer)"
            else
                bad "golden: got '$ch' want '$EXPECT'"
            fi
            ;;
        2)
            if printf '%s' "$out" | grep -q mint_not_trusted; then
                ok "nested_mint -> mint_not_trusted"
            else
                bad "nested_mint: $(printf '%s' "$out" | cut -c1-90)"
            fi
            ;;
        3)
            if printf '%s' "$out" | grep -q zero_capacity; then
                ok "zero_capacity -> zero_capacity"
            else
                bad "zero_capacity: $(printf '%s' "$out" | cut -c1-90)"
            fi
            ;;
        4)
            if printf '%s' "$out" | grep -q registration_expired; then
                ok "expired -> registration_expired"
            else
                bad "expired: $(printf '%s' "$out" | cut -c1-90)"
            fi
            ;;
    esac
done < /tmp/pv-frames.txt

EXPECTED_CASES=$(grep -c '^{' /tmp/pv-frames.txt)
if [ "$n" -ne "$EXPECTED_CASES" ]; then
    bad "only $n of $EXPECTED_CASES frames were driven"
fi

caps=$(ssh -o BatchMode=yes "root@$ROUTER" \
    "printf '{\"version\":1,\"request_id\":\"pv-caps\",\"operation_id\":\"pv-caps\",\"method\":\"capabilities\"}\n' | socat -t 5 - UNIX-CONNECT:$RD/s.sock" 2>/dev/null)
if printf '%s' "$caps" | grep -q validate_registration.v1; then
    ok "capabilities advertise validate_registration.v1"
else
    bad "capabilities do not advertise the capability: $(printf '%s' "$caps" | cut -c1-90)"
fi
if printf '%s' "$caps" | grep -qE 'settlement|swap'; then
    bad "capabilities advertise a money-moving surface"
else
    ok "capabilities advertise no money-moving surface"
fi

ssh -o BatchMode=yes "root@$ROUTER" \
    "for p in \$(pgrep -f '[t]ollgate-spilman-sidecar'); do kill \$p 2>/dev/null; done" 2>/dev/null

printf 'PEER_VERIFY_FAILURES=%s\n' "$fail"
exit $([ "$fail" -eq 0 ] && echo 0 || echo 1)
