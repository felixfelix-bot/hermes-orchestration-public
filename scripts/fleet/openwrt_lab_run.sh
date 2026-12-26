#!/usr/bin/env bash
# openwrt_lab_run.sh — snapshot-per-run orchestrator for the OpenWrt VM CI lab.
#
# Runs on the LAB HOST. It only orchestrates (trusted); the actual test code
# executes INSIDE the LXD VM via `lxc exec`, so untrusted PR code never runs on
# the host. Restores the immutable base snapshot every run.
#
# Usage:
#   openwrt_lab_run.sh --backend go --tier smoke --target-kind branch --target-ref main
# Env overrides: OPENWRT_LAB_VM, OPENWRT_LAB_SNAP, OPENWRT_LAB_POLICY, PUBLISH
set -euo pipefail

VM="${OPENWRT_LAB_VM:-router-lab}"
SNAP="${OPENWRT_LAB_SNAP:-base}"
POL="${OPENWRT_LAB_POLICY:-$HOME/.hermes/bot/openwrt_lab.json}"
BACKEND="${BACKEND:-go}"
TIER="${TIER:-smoke}"
TARGET_KIND="${TARGET_KIND:-branch}"    # branch|pr|commit
TARGET_REF="${TARGET_REF:-main}"
PUBLISH="${PUBLISH:-false}"
RUN_ID="${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
HOST_REPORTS="${HOST_REPORTS:-$HOME/reports/openwrt-lab/$RUN_ID}"

log() { echo "[openwrt-lab] $*"; }
lxc_() { sudo -n lxc "$@"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --backend) BACKEND="$2"; shift 2 ;;
    --tier) TIER="$2"; shift 2 ;;
    --target-kind) TARGET_KIND="$2"; shift 2 ;;
    --target-ref) TARGET_REF="$2"; shift 2 ;;
    --publish) PUBLISH=true; shift ;;
    *) log "unknown arg: $1"; exit 2 ;;
  esac
done

# 0. validate selection against the deployed policy
python3 - "$POL" "$BACKEND" "$TIER" <<'PY'
import json, sys
try:
    pol = json.load(open(sys.argv[1]))
except Exception:
    pol = {"backends": ["go"], "tiers": ["smoke"]}
assert sys.argv[2] in pol.get("backends", []), f"backend {sys.argv[2]} not allowed"
assert sys.argv[3] in pol.get("tiers", []), f"tier {sys.argv[3]} not allowed"
PY

mkdir -p "$HOST_REPORTS"
log "run=$RUN_ID backend=$BACKEND tier=$TIER target=$TARGET_KIND:$TARGET_REF"

# Phase V2 — keep OpenWrt image/package fetches off the metered LAN. The lab run
# pulls stock images + packages inside the VM, so on a LAN host it must be
# hermetic (cached) or explicitly overridden. On the build VPS the guard allows.
GUARD="$(dirname "$0")/openwrt_build_guard.py"
if [ "${OPENWRT_LAB_ALLOW_FETCH:-0}" != "1" ] && [ -f "$GUARD" ]; then
  if ! python3 "$GUARD" --host "${FLEET_NODE:-$(hostname)}" >/dev/null 2>&1; then
    log "BLOCKED: OpenWrt lab fetch on a metered LAN host (Phase V2)."
    python3 "$GUARD" --host "${FLEET_NODE:-$(hostname)}" >&2 || true
    log "Run on a build VPS (node-c/node-d), or set OPENWRT_LAB_ALLOW_FETCH=1 after caching."
    exit 3
  fi
fi

# 1. immutable restore + start
lxc_ stop "$VM" --force >/dev/null 2>&1 || true
lxc_ restore "$VM" "$SNAP"
lxc_ start "$VM"
for _ in $(seq 1 60); do lxc_ exec "$VM" -- true 2>/dev/null && break; sleep 2; done

# 2. fetch the requested revision inside the guest
case "$TARGET_KIND" in
  pr)      FETCH="git fetch origin pull/$TARGET_REF/head && git checkout -f FETCH_HEAD" ;;
  commit)  FETCH="git fetch origin && git checkout -f $TARGET_REF" ;;
  # A branch target MUST advance to origin/<branch>: `git checkout -f <branch>`
  # leaves a checked-out, behind branch untouched (observed 2026-10-06 — the VM
  # ran 78-commit-stale code and the smoke suite called a virtual-lab.py flag
  # that stale checkout did not accept). Hard-reset to the fetched ref.
  *)       FETCH="git fetch origin && git reset --hard origin/$TARGET_REF" ;;
esac
# The guest's DNS (systemd-resolved over the lxd bridge) is intermittently slow
# right after a snapshot restore; retry the fetch a few times before failing.
lxc_ exec "$VM" -- bash -lc \
  "cd /opt/prta && for i in 1 2 3 4 5; do ($FETCH) && exit 0; echo \"target fetch retry \$i\"; sleep 5; done; echo 'target fetch failed'; exit 3"

# 2b. Apply the inline-backend-deploy patch (best-effort). The committed
# framework installs the backend from an .ipk via opkg, which fails on the
# OpenWrt 24.10 image (opkg lock / apk). The patch (baked at
# /root/prta-inline.patch, generated against the pinned framework ref) deploys a
# raw tollgate-wrt ELF inline instead. Harmless no-op if the patch is absent or
# already applied. See patches/framework/router-vm-smoke-inline-deploy.patch.
lxc_ exec "$VM" -- bash -lc \
  "cd /opt/prta && if [ -f /root/prta-inline.patch ] && git apply --check /root/prta-inline.patch 2>/dev/null; then git apply /root/prta-inline.patch && echo 'inline-deploy: applied'; elif grep -q 'deploying backend' scripts/router-vm-smoke.sh; then echo 'inline-deploy: already active'; else echo 'inline-deploy: not applicable (target ref differs from the patch base)'; fi"

# 3. run the suite inside the guest (isolation boundary)
# Backend deploy (2026-10-06): the committed framework's router-vm-smoke.sh
# deploys the backend via the pytest conftest, gated on TOLLGATE_BINARY (a
# prebuilt tollgate-wrt .ipk) or TOLLGATE_BRANCH (a CI .ipk ref). deploy.sh
# treats a non-.ipk --binary value as a git hash to CROSS-COMPILE, so passing a
# raw ELF is wrong. With neither set the backend is expected pre-deployed (it
# is not), so the router never listens on :2121. Pass these through from the
# caller; if unset, warn — the lab needs an .ipk or a branch. (The bare node-f
# venue works because it runs an uncommitted local patch of router-vm-smoke.sh
# that deploys a raw ELF inline — captured in
# patches/framework/router-vm-smoke-inline-deploy.patch.)
if [ -z "${TOLLGATE_BINARY:-}" ] && [ -z "${TOLLGATE_BRANCH:-}" ]; then
  log "WARN: no TOLLGATE_BINARY (.ipk) or TOLLGATE_BRANCH set — the backend will not deploy and the suite will fail on :2121"
fi
set +e
lxc_ exec "$VM" -- bash -lc \
  "cd /opt/prta && export BACKEND='$BACKEND' TIER='$TIER' PUBLISH='$PUBLISH' TOLLGATE_BINARY='${TOLLGATE_BINARY:-}' TOLLGATE_BRANCH='${TOLLGATE_BRANCH:-}' TOLLGATE_ROUTER_ARCH='${TOLLGATE_ROUTER_ARCH:-x86_64}' && ./scripts/router-vm-smoke.sh"
RC=$?
set -e

# 4. collect artifacts from the guest
lxc_ file pull -r "$VM/opt/prta/results" "$HOST_REPORTS/" 2>/dev/null || \
  log "no results dir to pull"

# 5. always stop the VM
lxc_ stop "$VM" --force >/dev/null 2>&1 || true
log "done rc=$RC reports=$HOST_REPORTS"
exit "$RC"
