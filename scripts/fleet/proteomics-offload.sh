#!/usr/bin/env bash
# proteomics-offload.sh — run CPU/RAM-heavy R, pytest, or LaTeX work off-box.
# RUNNERS order must match [proteomics_runners] in inventory.ini.
set -uo pipefail
export LC_ALL=C LANG=C
SYNC_BACK=0
if [ "${1:-}" = "--sync-back" ]; then SYNC_BACK=1; shift; fi
SRC="${1:?usage: proteomics-offload.sh [--sync-back] <src-dir> <command...>}"
shift
[ "$#" -gt 0 ] || set -- make
SRC="$(cd "$SRC" && pwd)"
LABEL="$(basename "$SRC")-$(date +%Y%m%d%H%M%S)-$$"
REMOTE_BASE="/srv/hermes-proteomics"
SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=8)

# Desired state, rendered from config-as-code by role 85-proteomics-runner
# (roles/85-proteomics-runner/templates/proteomics-offload.env.j2). Reading it
# here is what makes PROTEOMICS_RUNNER_FORCE infrastructure instead of a variable
# that lives only in the shell of whoever happened to set it.
PROTEOMICS_OFFLOAD_ENV="${PROTEOMICS_OFFLOAD_ENV:-$HOME/.hermes/proteomics-offload.env}"
if [ -r "$PROTEOMICS_OFFLOAD_ENV" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$PROTEOMICS_OFFLOAD_ENV"
  set +a
fi
RUNNERS=(
  "node-g|fleet@192.0.2.2.25|/home/fleet/.ssh/id_ed25519"
  "node-f|fleet@192.0.2.2.20|/home/fleet/.ssh/id_ed25519"
  "node-e|fleet@192.0.2.2.21|/home/fleet/.ssh/id_ed25519"
)
pick_runner() {
  local spec name host key
  for spec in "${RUNNERS[@]}"; do
    IFS='|' read -r name host key <<<"$spec"
    [ -r "$key" ] || continue
    if [ -n "${PROTEOMICS_RUNNER_FORCE:-}" ]; then
      [ "$name" = "$PROTEOMICS_RUNNER_FORCE" ] || continue
      ssh "${SSH_OPTS[@]}" -i "$key" "$host" true >/dev/null 2>&1 && { printf '%s|%s|%s\n' "$name" "$host" "$key"; return 0; }
      continue
    fi
    # Headroom: load average per CPU < 1.0 and more than 20 GiB free on /.
    if ssh "${SSH_OPTS[@]}" -i "$key" "$host" 'python3 -c "import os,shutil,sys;l=os.getloadavg()[0];c=os.cpu_count() or 1;f=shutil.disk_usage(\"/\").free;sys.exit(0 if (l/c<1.0 and f>20*1024**3) else 1)"' >/dev/null 2>&1; then
      printf '%s|%s|%s\n' "$name" "$host" "$key"; return 0
    fi
  done
  return 1
}
if ! SEL="$(pick_runner)"; then
  echo "proteomics-offload: no free runner; running locally under nice/ionice" >&2
  cd "$SRC" || exit 3
  exec nice -n 15 ionice -c3 "$@"
fi
IFS='|' read -r NAME HOST KEY <<<"$SEL"
RDIR="$REMOTE_BASE/$LABEL"
echo "proteomics-offload: runner=$NAME host=$HOST dir=$RDIR cmd=$*" >&2
ssh "${SSH_OPTS[@]}" -i "$KEY" "$HOST" "mkdir -p '$RDIR'" || exit 3
cleanup_remote_stage() { ssh "${SSH_OPTS[@]}" -i "$KEY" "$HOST" "rm -rf '$RDIR'" >/dev/null 2>&1 || true; }
trap cleanup_remote_stage EXIT INT TERM
# output/ is regenerable; do not exclude .git or data/ (the latter is per-machine input).
EXCLUDES=(--exclude 'output/')
if ! rsync -aHAX --delete --partial "${EXCLUDES[@]}" -e "ssh ${SSH_OPTS[*]} -i $KEY" "$SRC/" "$HOST:$RDIR/"; then
  echo "proteomics-offload: rsync failed; running locally" >&2
  cd "$SRC" || exit 3
  exec nice -n 15 ionice -c3 "$@"
fi
CMD_Q="$(printf '%q ' "$@")"
set +e
ssh "${SSH_OPTS[@]}" -i "$KEY" "$HOST" "PATH=/usr/local/bin:\$PATH hermes-proteomics-run '$RDIR' $CMD_Q"
rc=$?
set -e
if [ "$SYNC_BACK" = 1 ]; then
  # The stage dropped output/ on the way OUT (598 MiB of regenerable figures);
  # the return path pulls EXACTLY that tree back, because the rendered figures
  # are the deliverable. Carrying the stage's exclude onto this path would
  # silently return nothing at all.
  rsync -aHAX -e "ssh ${SSH_OPTS[*]} -i $KEY" "$HOST:$RDIR/output/" "$SRC/output/" || true
fi
exit "$rc"
