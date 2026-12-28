#!/usr/bin/env bash
# node-f_storage_relocate.sh — move root-LV directories to /data, safely.
#
# Root LV is 247G; /data is 688G and already holds ~556G free. Worktrees are
# already a bind mount of /data/worktrees. This script relocates the next tier
# of cold-but-large directories with rsync + checksum verification, keeping the
# original as <path>.old-<stamp> until an operator removes it.
#
# Dry-run by default. Never deletes source data. Never reboots.
#
# Usage:
#   node-f_storage_relocate.sh --dry-run
#   node-f_storage_relocate.sh --apply --only reports
#   node-f_storage_relocate.sh --apply
#   node-f_storage_relocate.sh --rollback reports
#
# Layout: /data/storage/<name>. Bind mounts are persisted in /etc/fstab with a
# marker line so --rollback can remove exactly what this script added.

set -euo pipefail
export LC_ALL=C LANG=C

STORE_ROOT="${STORE_ROOT:-/data/storage}"
STAMP="${STAMP:-$(date +%Y%m%d-%H%M%S)}"
FSTAB="${FSTAB:-/etc/fstab}"
MARKER="node-f-storage-relocate"

APPLY=0
ONLY=""
ROLLBACK=""

# name|absolute source|store subdir|method
ITEMS=(
  "reports|$HOME/reports|reports|symlink"
  "gopath-local|$HOME/gopath-local|gopath-local|bind"
  "android-sdk|$HOME/android-sdk|android-sdk|bind"
  "toolchains|$HOME/toolchains|toolchains|bind"
  "rescue-usb|$HOME/rescue-usb|rescue-usb|symlink"
  "hermes-backups|$HOME/.hermes/backups|hermes-backups|bind"
)

usage() {
  sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
}

die() { echo "ERROR: $*" >&2; exit 1; }
say() { echo "[relocate] $*"; }

while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1; shift ;;
    --dry-run) APPLY=0; shift ;;
    --only) ONLY="${2:-}"; shift 2 ;;
    --rollback) ROLLBACK="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

find_item() {
  local name="$1" row
  for row in "${ITEMS[@]}"; do
    if [ "${row%%|*}" = "$name" ]; then printf '%s\n' "$row"; return 0; fi
  done
  return 1
}

need_root() {
  sudo -n true 2>/dev/null || die "passwordless sudo is required for $*"
}

store_dir() { printf '%s/%s\n' "$STORE_ROOT" "$1"; }

is_symlink_done() {
  local src="$1" dst="$2"
  [ -L "$src" ] && [ "$(readlink -f "$src" 2>/dev/null || true)" = "$(readlink -f "$dst" 2>/dev/null || true)" ]
}

is_bind_done() {
  local src="$1" dst="$2"
  mountpoint -q "$src" 2>/dev/null || return 1
  [ "$(stat -c '%d:%i' "$src" 2>/dev/null)" = "$(stat -c '%d:%i' "$dst" 2>/dev/null)" ]
}

latest_old() {
  local src="$1"
  ls -1d "${src}.old-"* 2>/dev/null | sort | tail -1
}

verify_copy() {
  local src="$1" dst="$2"
  # Compare content without dereferencing symlinks; any difference is fatal.
  local out
  out=$(diff -qr --no-dereference -x "*.sock" "$src" "$dst" 2>&1 | grep -vE "is a socket|is a fifo|special file|Only in .*: .*\.sock$" | head -20 || true)
  if [ -n "$out" ]; then
    printf '%s\n' "$out"
    return 1
  fi
  return 0
}

add_fstab() {
  local dst="$1" src="$2" name="$3"
  if grep -q "^# ${MARKER} ${name}$" "$FSTAB" 2>/dev/null; then return 0; fi
  need_root "editing $FSTAB"
  printf '# %s %s\n%s %s none bind,nofail,x-systemd.requires-mounts-for=/data 0 0\n' \
    "$MARKER" "$name" "$dst" "$src" | sudo -n tee -a "$FSTAB" >/dev/null
  say "fstab: added $name"
}

remove_fstab() {
  local name="$1"
  grep -q "^# ${MARKER} ${name}$" "$FSTAB" 2>/dev/null || return 0
  need_root "editing $FSTAB"
  sudo -n sed -i "/^# ${MARKER} ${name}$/,+1d" "$FSTAB"
  say "fstab: removed $name"
}

relocate_one() {
  local name="$1" src="$2" sub="$3" method="$4"
  local dst; dst="$(store_dir "$sub")"

  case "$method" in
    symlink)
      if is_symlink_done "$src" "$dst"; then say "$name: already a symlink to $dst"; return 0; fi
      ;;
    bind)
      if is_bind_done "$src" "$dst"; then say "$name: already bind-mounted from $dst"; return 0; fi
      ;;
    *) die "unknown method for $name: $method";;
  esac

  [ -e "$src" ] || { say "$name: source missing, skip"; return 0; }
  [ -L "$src" ] || [ -d "$src" ] || die "$name: source is not a directory/symlink"

  local old; old="$(latest_old "$src" || true)"
  if [ -n "$old" ]; then
    say "$name: refusing — previous backup exists: $old"
    return 1
  fi

  say "$name: $src ($(du -sh "$src" 2>/dev/null | cut -f1)) -> $dst [$method]"
  if [ "$APPLY" -eq 0 ]; then
    say "$name: DRY-RUN (would rsync, verify, move to ${src}.old-${STAMP}, then ${method})"
    return 0
  fi

  need_root "creating $STORE_ROOT and bind mounts"
  sudo -n install -d -o "$(id -u)" -g "$(id -g)" "$STORE_ROOT"
  sudo -n install -d -o "$(id -u)" -g "$(id -g)" "$dst"

  say "$name: copying"
  rsync -rlptgoHAX --info=progress2 "$src/" "$dst/" >/dev/null
  say "$name: verifying checksums"
  verify_copy "$src" "$dst" || die "$name: checksum verification failed; source untouched"
  # catch writes that landed during the copy
  rsync -rlptgoHAX "$src/" "$dst/" >/dev/null
  verify_copy "$src" "$dst" || die "$name: second verification failed; source untouched"

  mv "$src" "${src}.old-${STAMP}"
  if [ "$method" = "symlink" ]; then
    ln -s "$dst" "$src"
    say "$name: symlink $(readlink "$src")"
  else
    mkdir -p "$src"
    sudo -n mount --bind "$dst" "$src"
    add_fstab "$dst" "$src" "$name"
    findmnt -n -o TARGET,SOURCE -T "$src" | tail -1
  fi
  say "$name: done; rollback with --rollback $name after verification"
}

rollback_one() {
  local name="$1" src="$2" sub="$3" method="$4"
  local dst; dst="$(store_dir "$sub")"
  local old; old="$(latest_old "$src" || true)"
  [ -n "$old" ] || die "$name: no ${src}.old-* backup found"
  if [ "$APPLY" -eq 0 ]; then
    say "$name: DRY-RUN rollback would restore $old"
    return 0
  fi
  need_root "unmounting/removing $src"
  if [ "$method" = "bind" ] && mountpoint -q "$src"; then
    sudo -n umount "$src"
    remove_fstab "$name"
  fi
  if [ -L "$src" ]; then rm -f "$src"; fi
  if [ -d "$src" ] && [ -z "$(ls -A "$src" 2>/dev/null)" ]; then rmdir "$src"; fi
  mv "$old" "$src"
  say "$name: restored $src from $old (copy at $dst left in place)"
}

run_row() {
  local row="$1" name src sub method
  IFS='|' read -r name src sub method <<<"$row"
  if [ -n "$ROLLBACK" ]; then
    [ "$name" = "$ROLLBACK" ] && rollback_one "$name" "$src" "$sub" "$method"
  else
    [ -z "$ONLY" ] || [ "$name" = "$ONLY" ] || return 0
    relocate_one "$name" "$src" "$sub" "$method"
  fi
}

main() {
  [ "$(id -u)" -eq 0 ] && die "run as the owning user (fleet), not root"
  findmnt -T /data >/dev/null 2>&1 || die "/data is not mounted"
  [ -d "$STORE_ROOT" ] || say "store root will be created: $STORE_ROOT"
  say "mode=$([ "$APPLY" -eq 1 ] && echo APPLY || echo DRY-RUN) stamp=$STAMP only=${ONLY:-all} rollback=${ROLLBACK:-none}"
  local row
  for row in "${ITEMS[@]}"; do run_row "$row"; done
  if [ "$APPLY" -eq 1 ]; then
    echo "== after =="
    df -h / /data | tail -2
  fi
}

main "$@"
