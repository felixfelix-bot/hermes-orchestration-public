#!/usr/bin/env bash
# openwrt_lab_provision_overlay.sh — make the LXD lab's OpenWrt overlay carry
# `curl` (durability for roles/63-openwrt-vm-lab).
#
# Why: the framework's pytest conftest runs `curl` ON the router for its health
# check. The nested OpenWrt has no DNS/network (so `opkg install curl` fails) and
# `prepare-image` creates its overlay WITHOUT curl. The bare lab (node-f) has a
# curl-bearing overlay (provisioned when it had network). This copies that
# overlay into the LXD guest and rebases its backing path to the guest's base,
# then the base snapshot is re-baked by the caller.
#
# Run on the LAB HOST (node-e) as the user that can `lxc exec` the guest.
#
# Usage:
#   openwrt_lab_provision_overlay.sh [--src user@host] [--rel] [--dry-run]
#     --src  host holding the provisioned overlay (default: bare lab node-f)
#     --rel  also stop/restart the guest so the base snapshot can be re-baked
set -euo pipefail

SRC="${OPENWRT_LAB_CURL_OVERLAY_SRC:-fleet@192.0.2.2.20}"
VM="${OPENWRT_LAB_VM:-router-lab}"
REL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC="$2"; shift 2 ;;
    --rel) REL=1; shift ;;
    --dry-run) echo "would copy curl overlay from $SRC into $VM"; exit 0 ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

REMOTE_OVERLAY="\$HOME/tollgate-virtual-lab/overlays/tollgate-poc.qcow2"
GUEST_OVERLAY="/root/tollgate-virtual-lab/overlays/tollgate-poc.qcow2"
BASE="/root/tollgate-virtual-lab/images/openwrt-base.qcow2"

echo "[overlay] copying curl-bearing overlay from $SRC -> $VM"
# Ensure the guest agent is up.
for _ in $(seq 1 30); do lxc exec "$VM" -- true 2>/dev/null && break; sleep 2; done

# Stream (lxc file push truncates large files on this VM; `cat | lxc exec` does not).
ssh -o BatchMode=yes -o ConnectTimeout=10 "$SRC" "cat $REMOTE_OVERLAY" \
  | lxc exec "$VM" -- bash -lc "cp -f $GUEST_OVERLAY ${GUEST_OVERLAY}.bak 2>/dev/null; cat > $GUEST_OVERLAY"

lxc exec "$VM" -- bash -lc \
  "cd \$(dirname $GUEST_OVERLAY) && qemu-img rebase -u -F qcow2 -b $BASE \$(basename $GUEST_OVERLAY) && \
   qemu-img check \$(basename $GUEST_OVERLAY) >/dev/null && echo '[overlay] rebased + verified'"

if [ "$REL" = 1 ]; then
  echo "[overlay] restoring base (stop/restore/start) so it can be re-baked"
  lxc stop "$VM" --force >/dev/null 2>&1 || true
  lxc restore "$VM" "${OPENWRT_LAB_VM_BASE_SNAPSHOT:-base}" 2>/dev/null || true
  lxc start "$VM"
fi
echo "[overlay] done"
