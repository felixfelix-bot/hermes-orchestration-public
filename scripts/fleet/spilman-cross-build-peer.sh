#!/usr/bin/env bash
# Cross-node build: compile the sidecar on a PEER with an independent toolchain.
#
# Why: a lane that runs an artifact built on the author's box proves the lane,
# not the build. Two hosts compiling the same source to the same sha256 is a
# reproducibility result no single-node lane can produce — and if the digests
# differ, that is a finding worth knowing before the artifact ships.
#
# node-b has no aarch64-linux-musl-gcc on the host, so the build runs in the
# pinned official rust image with the Debian cross gcc. The container's toolchain
# is therefore independent of node-f's.
#
# Usage:
#   bash scripts/fleet/spilman-cross-build-peer.sh [peer] [branch]
set -uo pipefail

PEER=${1:-node-b}
BRANCH=${2:-pr/spilman-sidecar-contract}
LOG=/tmp/spilman-crossbuild-$PEER.log

echo "=== cross-build on $PEER: $BRANCH ==="
ssh -o BatchMode=yes -o ServerAliveInterval=15 "$PEER" bash -s -- "$BRANCH" "$LOG" <<'REMOTE'
set -uo pipefail
BRANCH=$1; LOG=$2
WORK=$HOME/peer-sidecar-build
mkdir -p "$WORK"

if [ ! -d "$WORK/.git" ]; then
    git clone -q --filter=blob:none \
        https://github.com/example-user/tollgate-module-basic-go.git "$WORK" || exit 1
fi
cd "$WORK" || exit 1
git fetch -q origin "$BRANCH" || { echo "fetch failed"; exit 1; }
git checkout -q -B "$BRANCH" FETCH_HEAD || { echo "checkout failed"; exit 1; }
SHA=$(git rev-parse HEAD)
echo "source_sha=$SHA"

# Recreate the container each run; docker refuses a duplicate --name.
docker rm -f spilman-xbuild >/dev/null 2>&1 || true
# Build in the background inside the container and return immediately: a cold
# cargo fetch of the pinned git crates exceeds any ssh timeout, and killing the
# ssh session must not kill the build.
docker run -d --name spilman-xbuild \
    -v "$WORK:/w" -w /w rust:1-bookworm \
    bash -c 'rustup target add aarch64-unknown-linux-musl > /tmp/b.log 2>&1
             apt-get update -qq >> /tmp/b.log 2>&1
             apt-get install -y -qq gcc-aarch64-linux-gnu >> /tmp/b.log 2>&1
             export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER=aarch64-linux-gnu-gcc
             export CC_aarch64_unknown_linux_musl=aarch64-linux-gnu-gcc
             cargo build --release --target aarch64-unknown-linux-musl \
                 --manifest-path sidecar/spilman/Cargo.toml >> /tmp/b.log 2>&1
             echo "BUILD_RC=$?" >> /tmp/b.log' >/dev/null

echo "container=spilman-xbuild started"
REMOTE

echo "--- waiting for the build (bounded) ---"
for i in $(seq 1 100); do
    sleep 12
    status=$(ssh -o BatchMode=yes -o ServerAliveInterval=15 "$PEER" \
        'docker ps -a --filter name=spilman-xbuild --format "{{.Status}}" 2>/dev/null | head -1')
    case "$status" in
        *"Exited"*)
            ssh -o BatchMode=yes "$PEER" 'docker logs spilman-xbuild 2>&1 | grep -E "BUILD_RC|^error" | tail -5'
            break
            ;;
        "") echo "container vanished (host restarted?)"; exit 1 ;;
        *) : ;;
    esac
    [ $((i % 5)) -eq 0 ] && echo "  still building (${i}0s, $status)"
done

echo "--- result ---"
ssh -o BatchMode=yes "$PEER" bash -s <<'REMOTE'
WORK=$HOME/peer-sidecar-build
if grep -q "BUILD_RC=0" <(docker logs spilman-xbuild 2>&1); then
    BIN="$WORK/sidecar/spilman/target/aarch64-unknown-linux-musl/release/tollgate-spilman-sidecar"
    if [ -f "$BIN" ]; then
        echo "peer_artifact_sha256=$(sha256sum "$BIN" | cut -d' ' -f1)"
    else
        echo "peer_artifact=MISSING"
    fi
else
    echo "PEER BUILD FAILED:"
    docker logs spilman-xbuild 2>&1 | tail -20
fi
REMOTE
