#!/usr/bin/env bash
# vps-sdk-build.sh — run an OpenWrt SDK package build on an UNMETERED build VPS.
#
# Why this exists (Phase V2, 2026-10-10): the documented SDK-build offload used
# to target node-b — a METERED LAN host. A feed build pulls `openwrt/sdk:<target>`
# (~2 GB) plus the full buildroot dependency closure (`dl/` tarballs + `feeds/`
# git clones) from the INTERNET, out through the metered gateway. The operator's
# directive is explicit: OpenWrt builds are fine, but they must run on the VPS,
# where internet cost is not metered.
#
# This driver is the metered-host replacement for the node-b-local build script:
# the build itself is BYTE-IDENTICAL to it (same pinned image, same feeds/sdk
# recipe, same in-container defconfig dance), but the container runs on a build
# VPS. Only the SDK image / dl / feeds traffic touches the VPS's own link.
#
# Usage:
#   vps-sdk-build.sh [--host HOST] [--repo DIR] [--pkg REL] [--jobs N]
#                    [--stage clone|rsync] [--prebuild PATH]... [--remote URL] <sdk-target>
#
#   --prebuild PATH   run `bash PATH` in the staged tree ON the VPS before the
#                     build (repeatable). Needed for packages that install a
#                     build-time artifact the repo does not commit, e.g.
#                     tollgate-wrt: net/tollgate-wrt/scripts/build-portal-bundle.sh
#
# Exit: 1 generic/disk · 2 <reserved> · 3 metered host or rsync failure ·
#       4 VPS could not fetch the commit (unpushed source) · 5 prebuild failed
#
#   HOST     ssh target of the build VPS (default: $VPS_SDK_HOST or node-c)
#   DIR      local repo checkout to build (default: ~/repos/feed-freedomtech)
#   REL      package dir relative to DIR    (default: net/tollgate-wrt)
#   N        parallel jobs on the VPS       (default: 2)
#   STAGE    how the SOURCE reaches the VPS (default: clone — see below)
#   URL      git remote the VPS pulls from  (default: $REPO_DIR's origin)
#
#   <sdk-target> is required: ramips-mt7621 | mediatek-filogic | x86-64 | ath79-generic
#
# SOURCE STAGING — clone (default) vs rsync (metered fallback):
#   clone  The VPS fetches the source from GitHub over ITS OWN unmetered link,
#          so NOTHING crosses the metered LAN. The source is fetched BY EXACT
#          SHA (not by branch tip) and then asserted to equal the local HEAD:
#            - unpushed local commits -> fetch fails, build refuses to start
#            - branch moved on remote -> still builds exactly the local commit
#          This is the point of the lane; use it whenever the commit is pushed.
#   rsync  Copies the working tree from this host to the VPS over the mesh.
#          THAT IS METERED TRAFFIC (measured 2026-10-10: 26 MB in 11 min, which
#          is exactly what this lane exists to avoid). Only for a tree that is
#          pushed nowhere — prefer pushing and using clone.
#
#   The VPS needs git access to $REMOTE_URL: a PUBLIC repo needs no credentials,
#   a private one needs a token-bearing URL or a credential helper ON THE VPS.
#
# Env:
#   VPS_SDK_HOST     default build VPS (else `node-c`)
#   VPS_SDK_JOBS     parallel jobs (default 2)
#   VPS_SDK_KEEP_CACHE  1 = keep dl/feeds cache on the VPS (default 1)
#   VPS_SDK_NO_PULL     1 = fail instead of pulling a missing image
#   VPS_SDK_WORKDIR  remote staging root (default /srv/hermes-build)
#   VPS_SDK_OUT      local artifact dir (default ~/sdk-out)
#   VPS_SDK_STAGE    clone | rsync (default clone)
#   VPS_SDK_REMOTE   override the remote URL the VPS clones from
#   VPS_SDK_MIN_FREE_GB  refuse to build below this many GiB free (default 12)
#   VPS_SDK_ALLOW_LAN   1 = permit running on a metered LAN host (escape hatch)
#
# The build-VPS placement guard (scripts/fleet/openwrt_build_guard.py) is
# consulted FIRST unless VPS_SDK_ALLOW_LAN=1: a metered LAN host must offload,
# not build. See state/fleet/openwrt_lab.json for the host policy.
set -euo pipefail

HOST="${VPS_SDK_HOST:-node-c}"
REPO_DIR="$HOME/repos/feed-freedomtech"
PKG_REL="net/tollgate-wrt"
JOBS="${VPS_SDK_JOBS:-2}"
KEEP_CACHE="${VPS_SDK_KEEP_CACHE:-1}"
REMOTE_BASE="${VPS_SDK_WORKDIR:-/srv/hermes-build}"
LOCAL_OUT="${VPS_SDK_OUT:-$HOME/sdk-out}"
SDK_PIN="v25.12.5"
STAGE="${VPS_SDK_STAGE:-clone}"
PREBUILDS=()                       # --prebuild PATH (repeatable): run in the staged tree, on the VPS
REMOTE_OVERRIDE="${VPS_SDK_REMOTE:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --repo) REPO_DIR="$2"; shift 2 ;;
    --pkg)  PKG_REL="$2";  shift 2 ;;
    --jobs) JOBS="$2";     shift 2 ;;
    --stage) STAGE="$2";   shift 2 ;;
    --prebuild) PREBUILDS+=("$2"); shift 2 ;;
    --remote) REMOTE_OVERRIDE="$2"; shift 2 ;;
    --) shift; break ;;
    -*) echo "unknown option: $1" >&2; exit 64 ;;
    *) break ;;
  esac
done
TARGET="${1:?usage: vps-sdk-build.sh [--host H] [--repo D] [--pkg R] [--jobs N] [--stage clone|rsync] [--remote URL] <sdk-target>}"

case "$STAGE" in
  clone|rsync) ;;
  *) echo "ERROR: --stage must be 'clone' or 'rsync' (got '$STAGE')" >&2; exit 64 ;;
esac

PKG_NAME="$(basename "$PKG_REL")"
IMAGE="openwrt/sdk:${TARGET}-${SDK_PIN}"

case "$TARGET" in
  ramips-mt7621)    SDK_ARCH="mipsel_24kc" ;;
  mediatek-filogic) SDK_ARCH="aarch64_cortex-a53" ;;
  x86-64)           SDK_ARCH="x86_64" ;;
  ath79-generic)    SDK_ARCH="mips_24kc" ;;
  *) echo "ERROR: unknown arch for target '$TARGET'" >&2; exit 1 ;;
esac

# ---- placement guard: the BUILD must happen on a build VPS ----------------
# Probe the REMOTE build host, not the controller. This script orchestrates a
# remote build, so the controller being a metered LAN box is irrelevant — what
# matters is that the container (and the SDK/dl/feeds pulls it does) runs on a
# build VPS. Verified 2026-10-10: probing the controller's own hostname made the
# guard block every legitimate remote run.
# Path is ../../fleet/ (this script lives in scripts/ops/openwrt-sdk/).
GUARD="$(cd "$(dirname "$0")" && pwd)/../../fleet/openwrt_build_guard.py"
if [ "${VPS_SDK_ALLOW_LAN:-0}" != "1" ]; then
  if [ ! -f "$GUARD" ]; then
    echo "vps-sdk-build: ERROR: placement guard not found at $GUARD" >&2
    echo "  Refusing to build without the metered-host guard (VPS_SDK_ALLOW_LAN=1 overrides)." >&2
    exit 3
  fi
  if ! python3 "$GUARD" --host "$HOST" >/dev/null 2>&1; then
    echo "vps-sdk-build: BLOCKED — build host '$HOST' is not a build VPS." >&2
    python3 "$GUARD" --host "$HOST" >&2 || true
    echo "  Point --host at a build VPS (node-c/node-d), or set VPS_SDK_ALLOW_LAN=1." >&2
    exit 3
  fi
fi

# ---- preflight ------------------------------------------------------------
[ -d "$REPO_DIR/.git" ] || { echo "ERROR: $REPO_DIR is not a git checkout" >&2; exit 1; }
[ -f "$REPO_DIR/$PKG_REL/Makefile" ] || { echo "ERROR: $PKG_REL/Makefile not found in $REPO_DIR" >&2; exit 1; }

SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15)
LABEL="sdk-${TARGET}-$(date +%Y%m%d%H%M%S)-$$"
RDIR="$REMOTE_BASE/$LABEL"
OUT_DIR="$LOCAL_OUT/${TARGET}"
LOG="$OUT_DIR/build.log"
mkdir -p "$OUT_DIR"; : > "$LOG"

log() { printf '[vps-sdk-build] %s\n' "$*" | tee -a "$LOG"; }

log "host=$HOST target=$TARGET image=$IMAGE jobs=$JOBS arch=$SDK_ARCH stage=$STAGE"
log "repo=$REPO_DIR pkg=$PKG_REL"

PKG_VERSION="$(grep '^PKG_VERSION:=' "$REPO_DIR/$PKG_REL/Makefile" | head -1 | cut -d= -f2)"
log "pkg_version=$PKG_VERSION"

if ! ssh "${SSH_OPTS[@]}" "$HOST" "command -v docker >/dev/null"; then
  log "ERROR: docker not available on $HOST"; exit 1
fi

# Disk headroom on the VPS: a cold buildroot run writes several GB of
# staging/build. Refuse early rather than fill the VPS root.
MIN_FREE="${VPS_SDK_MIN_FREE_GB:-12}"
VPS_FREE_GB="$(ssh "${SSH_OPTS[@]}" "$HOST" "df -BG --output=avail /srv 2>/dev/null | tail -1 | tr -dc '0-9'" || true)"
if [ -n "$VPS_FREE_GB" ] && [ "$VPS_FREE_GB" -lt "$MIN_FREE" ]; then
  log "ERROR: only ${VPS_FREE_GB}G free on $HOST (need >=${MIN_FREE}G)"; exit 1
fi
log "vps free at /srv: ${VPS_FREE_GB:-?}G (min ${MIN_FREE}G)"

cleanup_remote_stage() {
  # Kill the container FIRST, then remove its tree. Order matters: if the
  # controller dies mid-build the container keeps running, and removing $RDIR
  # out from under it leaves an orphan build burning CPU on a deleted mount
  # (observed 2026-10-10: two orphaned sdk containers after interrupted runs).
  ssh "${SSH_OPTS[@]}" "$HOST" \
    "docker rm -f '$LABEL' >/dev/null 2>&1 || true; rm -rf '$RDIR'" >/dev/null 2>&1 || true
}
trap cleanup_remote_stage EXIT INT TERM

ssh "${SSH_OPTS[@]}" "$HOST" "mkdir -p '$RDIR'" || exit 3

# ---- source staging -------------------------------------------------------
# The LOCAL commit is the reference point for both modes: whatever is deployed
# on the VPS must hash to exactly this, or we would be building source the
# operator never reviewed.
HEAD_SHA="$(git -C "$REPO_DIR" rev-parse HEAD)"

if [ "$STAGE" = "clone" ]; then
  REMOTE_URL="${REMOTE_OVERRIDE:-$(git -C "$REPO_DIR" remote get-url origin 2>/dev/null || true)}"
  [ -n "$REMOTE_URL" ] || { log "ERROR: no origin remote in $REPO_DIR (use --remote URL, or --stage rsync)"; exit 1; }

  log "clone: fetch $HEAD_SHA from $REMOTE_URL on $HOST (VPS link — not metered)"
  # Fetch the EXACT SHA rather than a branch tip: a branch that has moved on the
  # remote then still yields the reviewed commit, and an UNPUSHED commit fails
  # loudly here instead of silently building something else.
  #
  # GIT_TERMINAL_PROMPT=0 + GIT_ASKPASS=/bin/true are MANDATORY: without them a
  # private/inaccessible remote makes git block on an interactive credential
  # prompt that can never be answered over ssh, so the driver HANGS forever
  # instead of failing (observed 2026-10-10 on the private feed-freedomtech
  # origin). Fail fast, report clearly, exit 4.
  if ! ssh "${SSH_OPTS[@]}" "$HOST" \
        "set -e; export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/true GIT_SSH_COMMAND='ssh -o BatchMode=yes'; \
         git init -q '$RDIR' && cd '$RDIR' \
         && git remote add origin '$REMOTE_URL' \
         && git fetch -q --depth 1 origin '$HEAD_SHA' \
         && git checkout -q FETCH_HEAD" 2>&1 | tee -a "$LOG"; then
    log "ERROR: VPS could not fetch $HEAD_SHA from $REMOTE_URL."
    log "  Most likely cause: the local commit is NOT PUSHED (or the remote is"
    log "  private and $HOST has no credentials for it)."
    log "  Push the commit and re-run, or --stage rsync to build the local tree (METERED)."
    exit 4
  fi

  VPS_SHA="$(ssh "${SSH_OPTS[@]}" "$HOST" "git -C '$RDIR' rev-parse HEAD" | tr -d '[:space:]')"
  if [ "$VPS_SHA" != "$HEAD_SHA" ]; then
    log "ERROR: staged source != local HEAD — refusing to build the wrong source."
    log "  local HEAD  : $HEAD_SHA"
    log "  staged HEAD : $VPS_SHA"
    exit 4
  fi
  log "source verified: staged HEAD $VPS_SHA == local HEAD (zero metered transfer)"
else
  log "WARNING: --stage rsync copies the working tree over the mesh — THIS IS"
  log "         METERED traffic through the capped gateway (measured 26 MB in"
  log "         11 min on 2026-10-10). Prefer: push the branch, use clone mode."
  if ! rsync -aHAX --delete --partial --exclude '.git' \
        -e "ssh ${SSH_OPTS[*]}" "$REPO_DIR/" "$HOST:$RDIR/"; then
    log "ERROR: rsync to $HOST failed"; exit 3
  fi
  VPS_SHA="$(ssh "${SSH_OPTS[@]}" "$HOST" "git -C '$RDIR' rev-parse HEAD 2>/dev/null || true" | tr -d '[:space:]')"
  log "tree staged at $HOST:$RDIR (METERED; no .git in tree, staged HEAD=${VPS_SHA:-none})"
fi

# ---- pre-build steps (run IN the staged tree, ON the VPS) ------------------
# Some packages cannot be built from the committed tree alone. tollgate-wrt's
# Makefile installs files/tollgate-captive-portal-site/, which is deliberately
# NOT committed (#335: build in CI with an artifact, never commit built assets).
# CI runs `bash net/tollgate-wrt/scripts/build-portal-bundle.sh` as an explicit
# step before the SDK build; a driver that skips it fails at
# `cp: cannot stat '/workspace/net/tollgate-wrt/files/tollgate-captive-portal-site/.'`
# (observed 2026-10-10, after 95 s of compiling). Replicate the CI step here.
#
# These run on the VPS HOST, not inside the container: the bundle step does its
# own `git clone` + `npm ci`, and on the VPS that traffic is unmetered. Running
# it on a LAN host would reintroduce the exact metered leak this lane removes.
if [ "${#PREBUILDS[@]}" -gt 0 ]; then
  for pb in "${PREBUILDS[@]}"; do
    log "prebuild: $pb (in $HOST:$RDIR — VPS link, not metered)"
    if ! ssh "${SSH_OPTS[@]}" "$HOST" "cd '$RDIR' && bash '$pb'" 2>&1 | tee -a "$LOG"; then
      log "ERROR: prebuild step failed: $pb"
      log "  The tree is staged and verified, but the package cannot build without it."
      exit 5
    fi
    log "prebuild ok: $pb"
  done
fi

# Ensure the PINNED image. Never :latest (rebuilt upstream -> cache poisoning).
if ssh "${SSH_OPTS[@]}" "$HOST" "docker image inspect '$IMAGE' >/dev/null 2>&1"; then
  log "image cached on $HOST: $IMAGE"
elif [ "${VPS_SDK_NO_PULL:-0}" = "1" ]; then
  log "ERROR: image $IMAGE missing and VPS_SDK_NO_PULL=1"; exit 1
else
  log "pulling $IMAGE on $HOST (VPS link — not metered)"
  ssh "${SSH_OPTS[@]}" "$HOST" "docker pull -q '$IMAGE' >/dev/null"
fi

CACHE_ARGS=""
if [ "$KEEP_CACHE" = "1" ]; then
  # Cache ONLY dl + feeds. NEVER bind staging_dir/build_dir: the v25.12.5 image
  # ships a pre-defconfig staging_dir whose host/bin/gcc is a dangling symlink,
  # and make defconfig repairs it in-container only (else gperf host-compile
  # dies with "C compiler cannot create executables").
  #
  # The cache MUST live OUTSIDE $RDIR: the EXIT trap removes $RDIR, so a cache
  # inside it would be deleted on every run and the lane would re-download the
  # whole dependency closure each time (seen 2026-10-10 — defeats the point).
  CACHE_ROOT="$REMOTE_BASE/.sdk-cache/${TARGET}"
  ssh "${SSH_OPTS[@]}" "$HOST" "mkdir -p '$CACHE_ROOT/dl' '$CACHE_ROOT/feeds'"
  CACHE_ARGS="-v $CACHE_ROOT/dl:/builder/dl -v $CACHE_ROOT/feeds:/builder/feeds"
  log "cache (persisted): $HOST:$CACHE_ROOT"
fi

log "build start $(date -u +%Y-%m-%dT%H:%M:%SZ)"

# The inner recipe is byte-identical to the verified node-b driver: the checkout
# REPLACES the SDK's pinned 'packages' feed (gh-action-sdk FEEDNAME model).
ssh "${SSH_OPTS[@]}" "$HOST" \
  "docker run --rm -i --name '$LABEL' -u root -v '$RDIR':/workspace -v '$RDIR/out':/out $CACHE_ARGS \
     -e JOBS='$JOBS' -e PKG_NAME='$PKG_NAME' -e SDK_ARCH='$SDK_ARCH' \
     '$IMAGE' /bin/bash -se" <<'INNER' 2>&1 | tee -a "$LOG"
set -euo pipefail
echo "[inner] SDK builder starting: $(date -u)"
cd /builder
[ -d ./scripts ] || ./setup.sh
cp feeds.conf.default feeds.conf
sed -i 's|^src-git packages .*|src-link packages /workspace|' feeds.conf
grep -E '^(src-git|src-link) (packages|base|luci|routing)' feeds.conf
rm -rf feeds/tollgate feeds/tollgate.index feeds/tollgate.targetindex \
       feeds/packages feeds/packages.index feeds/packages.targetindex
./scripts/feeds update -a
./scripts/feeds install tollgate-wrt golang golang1.27 nodogsplash jq
make defconfig
{
  grep -E '^CONFIG_TARGET' .config 2>/dev/null || true
  printf '# CONFIG_ALL is not set\n# CONFIG_ALL_KMODS is not set\n# CONFIG_ALL_NONSHARED is not set\n'
  printf 'CONFIG_PACKAGE_tollgate-wrt=y\nCONFIG_PACKAGE_nodogsplash=y\nCONFIG_PACKAGE_jq=y\n'
} > .config.min
mv .config.min .config
make defconfig
echo "[inner] enabled packages (=y): $(grep -c '=y' .config)"
echo "[inner] BUILD START $(date -u)"
make -j"$JOBS" package/tollgate-wrt/compile V=s
echo "[inner] BUILD END exit=0 $(date -u)"
IPK="$(find bin/packages -name 'tollgate-wrt-*.apk' -o -name 'tollgate-wrt_*.ipk' 2>/dev/null | head -1)"
if [ -z "$IPK" ]; then
  echo "[inner] ERROR: no tollgate-wrt package (apk or ipk) under bin/packages"
  find bin/packages -maxdepth 3 -type f 2>/dev/null | head -20 || true
  exit 1
fi
echo "[inner] package found: $IPK"
cp "$IPK" /out/
echo "[inner] copied $(basename "$IPK") to /out/"
INNER

rsync -aHAX -e "ssh ${SSH_OPTS[*]}" "$HOST:$RDIR/out/" "$OUT_DIR/" || true

PKG_FILE="$(ls -1 "$OUT_DIR"/tollgate-wrt-*.apk "$OUT_DIR"/tollgate-wrt_*.ipk 2>/dev/null | head -1 || true)"
if [ -z "$PKG_FILE" ]; then
  log "ERROR: build finished but no tollgate-wrt package in $OUT_DIR (see $LOG)"; exit 1
fi
log "SUCCESS pkg=$PKG_FILE"
echo "$PKG_FILE"
