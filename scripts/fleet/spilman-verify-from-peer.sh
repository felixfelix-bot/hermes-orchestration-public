#!/usr/bin/env bash
# Verify the RUNNING sidecar from a PEER node's vantage point.
#
# What this proves and what it does not, stated up front because the distinction
# is the whole value of the check:
#
#   PROVES: a second fleet node, over its own network path, can reach the
#           labgrid-deployed sidecar, drive it over its socket, and see the same
#           derived channel id and the same refusal codes. That exercises the
#           transport and the device from somewhere other than the machine that
#           built and started it.
#   DOES NOT: reproduce the compile on the peer. node-b has no aarch64-musl cross
#           linker on the host and its docker daemon would not return container
#           output over this session, so the binary under test is the one node-f
#           built. A two-host reproducibility result would need that fixed.
#
# Usage:
#   bash scripts/fleet/spilman-verify-from-peer.sh [peer] [router-ip]
set -uo pipefail

PEER=${1:-node-b}
ROUTER=${2:-192.0.2.50.205}
BIN=${BIN:-/home/fleet/worktrees/go-spilman-sidecar/sidecar/spilman/target/aarch64-unknown-linux-musl/release/tollgate-spilman-sidecar}
FIXTURE=${FIXTURE:-/home/fleet/worktrees/go-spilman-sidecar/sidecar/spilman/tests/fixtures/registration_golden.json}

[ -f "$BIN" ] || { echo "no artifact at $BIN"; exit 1; }
DIGEST=$(sha256sum "$BIN" | cut -d' ' -f1)
echo "=== artifact under test: sha256 $DIGEST ==="

echo "=== ship the artifact to $PEER ==="
scp -q -o BatchMode=yes "$BIN" "$PEER:/tmp/sb-peer-binary" || { echo "scp to peer failed"; exit 1; }
PEER_DIGEST=$(ssh -o BatchMode=yes "$PEER" 'sha256sum /tmp/sb-peer-binary' | cut -d' ' -f1)
[ "$PEER_DIGEST" = "$DIGEST" ] && echo "  ok   peer has the identical bytes" \
    || { echo "  FAIL peer digest $PEER_DIGEST != $DIGEST"; exit 1; }

# Build the frames here (node-f has python3); the peer only orchestrates.
python3 - "$FIXTURE" > /tmp/sb-frames.txt <<'PY'
import json, sys
g = json.load(open(sys.argv[1]))
nested = json.loads(g["nested_params_json"])
reg = g["registration"]
def params(**over):
    p = {"receiver_secret_hex": g["receiver_secret_hex"],
         "trusted_mint_url": g["trusted_mint_url"],
         "trusted_keyset_info": g["trusted_keyset_info"],
         "registration": json.loads(json.dumps(reg)),
         "params_json": json.dumps(nested, sort_keys=True, separators=(",", ":")),
         "now_unix": 1700000000}
    for k, v in over.items():
        if k in p: p[k] = v
        else:
            t, _, f = k.partition("__"); p[t][f] = v
    return p
def nw(**c): return json.dumps({**nested, **c}, sort_keys=True, separators=(",", ":"))
cases = {
    "golden": params(),
    "nested_mint": params(params_json=nw(mint="https://evil.example")),
    "zero_capacity": params(registration__capacity=0),
    "expired": params(now_unix=4102444801),
}
for name, p in cases.items():
    print(json.dumps({"version":1,"request_id":"peer-"+name,"operation_id":"peer-"+name,
                      "method":"validate_registration","params":p}))
print("EXPECT_CHANNEL " + g["expected"]["channel_id"])
PY
grep -c '^{' /tmp/sb-frames.txt >/dev/null || { echo "frame build failed"; exit 1; }
scp -q -o BatchMode=yes /tmp/sb-frames.txt "$PEER:/tmp/sb-frames.txt" || exit 1
echo "  ok   $(grep -c '^{' /tmp/sb-frames.txt) frames shipped to the peer"

echo "=== $PEER deploys to the router and drives it ==="
# Ship the remote payload as a FILE and run it. Piping a heredoc into `ssh bash
# -s` fails here: the payload itself runs ssh and scp, which consume the same
# stdin the heredoc is delivered on, so the run truncates and every line of
# output is swallowed. A file has no stdin to fight over.
PEER_SCRIPT=$(dirname "${BASH_SOURCE[0]}")/spilman-peer-verify-remote.sh
EXPECT_CHANNEL=$(grep '^EXPECT_CHANNEL ' /tmp/sb-frames.txt | cut -d' ' -f2)
scp -q -o BatchMode=yes "$PEER_SCRIPT" "$PEER:/tmp/spilman-peer-verify-remote.sh" || exit 1
scp -q -o BatchMode=yes "$BIN" "$PEER:/tmp/sb-peer-binary" || exit 1
rc=0
ssh -o BatchMode=yes -o ServerAliveInterval=15 "$PEER" \
    "sh /tmp/spilman-peer-verify-remote.sh '$ROUTER' /tmp/sb-peer-binary /tmp/sb-frames.txt '$EXPECT_CHANNEL'" || rc=$?
echo "=== rc=$rc ==="
exit $rc
REMOTE_UNUSED=1
: <<'OBSOLETE'
set -uo pipefail
ROUTER=$1
RD=/tmp/peer-verify
fail=0
ok()  { printf '  ok   %s\n' "$*"; }
bad() { printf '  FAIL %s\n' "$*"; fail=$((fail+1)); }

ssh -o BatchMode=yes -o ConnectTimeout=8 "root@$ROUTER" "mkdir -p $RD && chmod 700 $RD" \
    || { echo "  FAIL cannot create $RD on $ROUTER"; exit 1; }
ok "peer reached the router"

# Kill by pid: BusyBox has pgrep but no pkill, and the binary runs as ./<name>.
ssh -o BatchMode=yes "root@$ROUTER" "for p in \$(pgrep -f '[t]ollgate-spilman-sidecar'); do kill \$p 2>/dev/null; done; sleep 0.4" 2>/dev/null
scp -O -q -o BatchMode=yes /tmp/sb-peer-binary "root@$ROUTER:$RD/tollgate-spilman-sidecar" \
    || { echo "  FAIL peer->router scp failed"; exit 1; }
RSHA=$(ssh -o BatchMode=yes "root@$ROUTER" "sha256sum $RD/tollgate-spilman-sidecar" | cut -d' ' -f1)
ok "peer deployed the artifact (remote sha ${RSHA%????????????????????????????????????????????????})"

ssh -o BatchMode=yes "root@$ROUTER" \
    "cd $RD && setsid ./tollgate-spilman-sidecar --socket $RD/s.sock >$RD/log 2>&1 & sleep 1.2; test -S $RD/s.sock && echo BOUND" \
    >/tmp/pv-start.txt 2>&1
if grep -q BOUND /tmp/pv-start.txt; then ok "peer started the sidecar"; else bad "peer could not start it"; cat /tmp/pv-start.txt; exit 1; fi

EXPECT=$(grep '^EXPECT_CHANNEL ' /tmp/sb-frames.txt | cut -d' ' -f2)
n=0
grep '^{' /tmp/sb-frames.txt | while IFS= read -r frame; do
    n=$((n+1))
    out=$(ssh -o BatchMode=yes "root@$ROUTER" \
        "printf '%s\n' '$frame' | socat -t 10 - UNIX-CONNECT:$RD/s.sock" 2>/dev/null)
    case $n in
      1) ch=$(printf '%s' "$out" | sed -n 's/.*"channel_id":"\([^"]*\)".*/\1/p')
         [ "$ch" = "$EXPECT" ] && ok "golden: channel_id matches (from the peer)" \
             || bad "golden: got '$ch' want '$EXPECT'" ;;
      2) printf '%s' "$out" | grep -q mint_not_trusted && ok "nested_mint -> mint_not_trusted" \
             || bad "nested_mint: $(printf '%s' "$out" | cut -c1-90)" ;;
      3) printf '%s' "$out" | grep -q zero_capacity && ok "zero_capacity -> zero_capacity" \
             || bad "zero_capacity: $(printf '%s' "$out" | cut -c1-90)" ;;
      4) printf '%s' "$out" | grep -q registration_expired && ok "expired -> registration_expired" \
             || bad "expired: $(printf '%s' "$out" | cut -c1-90)" ;;
    esac
done

caps=$(ssh -o BatchMode=yes "root@$ROUTER" \
    "printf '{\"version\":1,\"request_id\":\"pv-caps\",\"operation_id\":\"pv-caps\",\"method\":\"capabilities\"}\n' | socat -t 5 - UNIX-CONNECT:$RD/s.sock" 2>/dev/null)
printf '%s' "$caps" | grep -q validate_registration.v1 && ok "capabilities advertise validate_registration.v1" \
    || bad "capabilities missing the capability"

ssh -o BatchMode=yes "root@$ROUTER" "for p in \$(pgrep -f '[t]ollgate-spilman-sidecar'); do kill \$p 2>/dev/null; done" 2>/dev/null
echo "PEER_VERIFY_FAILURES=$fail"
[ "$fail" -eq 0 ]
REMOTE
rc=$?
echo "=== rc=$rc ==="
exit $rc
