#!/usr/bin/env bash
# Canonical source: scripts/fleet/build-offload.sh (repo) — installed to
# ~/.hermes/scripts/build-offload.sh by role 79-build-runner. Edit HERE, then
# converge; the RUNNERS list below must match the [build_runners] +
# [ephemeral_runners] inventory groups (tests/test_build_runner_role.py enforces
# it).
# build-offload.sh — run a heavy build/test tree on a dedicated build runner
# (node-g LAN primary; inr2 ephemeral overflow; node-c WAN last) instead of on
# the Hermes host, so a `go build -race` / `make test` never competes with the
# gateway or workers.
# Runner choice is FIRST-FIT in RUNNERS order, not least-loaded: the first
# runner that is up and passes the headroom probe below wins.
#
# Usage:
#   build-offload.sh [--sync-back] <src-dir> <command...>
#
# Examples:
#   build-offload.sh ~/worktrees/t_abc go test -race ./...
#   build-offload.sh --sync-back ~/worktrees/t_abc make dist
#
# Env:
#   BUILD_RUNNER_FORCE=node-g|inr2|node-c   pin a runner (skip the load probe)
#
# Falls back to running locally (nice/ionice) when no runner is free.
set -uo pipefail
export LC_ALL=C LANG=C

SYNC_BACK=0
if [ "${1:-}" = "--sync-back" ]; then SYNC_BACK=1; shift; fi
SRC="${1:?usage: build-offload.sh [--sync-back] <src-dir> <command...>}"
shift
[ "$#" -gt 0 ] || set -- make
SRC="$(cd "$SRC" && pwd)"
LABEL="$(basename "$SRC")-$(date +%Y%m%d%H%M%S)-$$"
REMOTE_BASE="/srv/hermes-build"
SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=8)

# name|host|key[|port]   (port optional; default 22)
# LAN-FIRST (operator 2026-10-09): WAN/NetBird egress goes through the METERED
# internet gateway. Prefer LAN/FIPS runners; only fall back to a WAN host when no
# LAN runner is reachable. inr2 (ephemeral VPS) and node-c (AWS) are both
# WAN-only and demoted to LAST: every retry burns metered traffic. inr2 is the
# roomier, idle box so it precedes the AWS host among the WAN fallbacks. The set
# here must match [build_runners] + [ephemeral_runners] (tests/test_build_runner_role.py).
RUNNERS=(
  "node-g|fleet@192.0.2.2.25|/home/fleet/.ssh/id_ed25519"
  "inr2|operator@example.com|/home/fleet/.ssh/id_ephemeral_buildbox|22022"
  "node-c|debian@203.0.113.128.219|/home/fleet/.ssh/id_hermes_vps"
)

# Build the per-runner ssh arg list (adds -p only when a non-empty port is set,
# so the persistent runners are unchanged).
runner_ssh_opts() {  # $1 = port
  local port="$1"
  if [ -n "$port" ]; then
    printf '%s\n' "${SSH_OPTS[@]}" -p "$port"
  else
    printf '%s\n' "${SSH_OPTS[@]}"
  fi
}

pick_runner() {
  local spec name host key port opts=()
  for spec in "${RUNNERS[@]}"; do
    IFS='|' read -r name host key port <<<"$spec"
    [ -r "$key" ] || continue
    mapfile -t opts < <(runner_ssh_opts "$port")
    if [ -n "${BUILD_RUNNER_FORCE:-}" ]; then
      [ "$name" = "$BUILD_RUNNER_FORCE" ] || continue
      if ssh "${opts[@]}" -i "$key" "$host" true >/dev/null 2>&1; then
        printf '%s|%s|%s|%s\n' "$name" "$host" "$key" "$port"
        return 0
      fi
      continue
    fi
    if ssh "${opts[@]}" -i "$key" "$host" \
        'python3 -c "import os,shutil,sys;l=os.getloadavg()[0];c=os.cpu_count() or 1;f=shutil.disk_usage(\"/\").free;sys.exit(0 if (l/c<1.0 and f>15*1024**3) else 1)"' \
        >/dev/null 2>&1; then
      printf '%s|%s|%s|%s\n' "$name" "$host" "$key" "$port"
      return 0
    fi
  done
  return 1
}

if ! SEL="$(pick_runner)"; then
  echo "build-offload: no free runner; running locally under nice/ionice" >&2
  # The runner path always cds into the staged tree (hermes-build-run `cd $d`);
  # the local fallback must be a real substitute: run IN the source tree, not in
  # the caller's cwd. Found live 2026-10-01: `go vet ./...` ran in $HOME instead.
  cd "$SRC" || exit 3
  exec nice -n 15 ionice -c3 "$@"
fi
IFS='|' read -r NAME HOST KEY PORT <<<"$SEL"
RDIR="$REMOTE_BASE/$LABEL"
# Per-runner ssh args (port only when set). All ssh/rsync below use these.
SSH_ARGS=()
mapfile -t SSH_ARGS < <(runner_ssh_opts "$PORT")
SSH_STR="ssh ${SSH_OPTS[*]} -i $KEY${PORT:+ -p $PORT}"
echo "build-offload: runner=$NAME host=$HOST${PORT:+ port=$PORT} dir=$RDIR cmd=$*" >&2

ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" "mkdir -p '$RDIR'" || exit 3

# Remove the staged tree no matter HOW this shell exits: a failed install, a
# failed build or a failing command must not leave /srv/hermes-build/<label>
# (node_modules included) behind to fill the runner's disk. The EXIT trap does
# not survive a SIGKILL of the controller — that is what hermes-build-reap
# (installed by role 79, hourly) covers.
cleanup_remote_stage() {
  ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" "rm -rf '$RDIR'" >/dev/null 2>&1 || true
}
trap cleanup_remote_stage EXIT INT TERM

RSYNC_EXCLUDES=(--exclude '.venv' --exclude 'node_modules' --exclude 'target'
                --exclude 'dist' --exclude 'build' --exclude '.gocache')
if [ "${BUILD_OFFLOAD_INCLUDE_BUILT:-0}" = "1" ]; then
  # Keep node_modules / dist in the transfer (e.g. a tree whose install or build
  # is more expensive than the rsync).
  RSYNC_EXCLUDES=(--exclude '.venv' --exclude 'target' --exclude '.gocache')
fi
if ! rsync -aHAX --delete --partial \
      "${RSYNC_EXCLUDES[@]}" \
      -e "$SSH_STR" "$SRC/" "$HOST:$RDIR/"; then
  echo "build-offload: rsync to runner failed; running locally" >&2
  ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" "rm -rf '$RDIR'" >/dev/null 2>&1 || true
  # Same substitute-for-the-runner contract as the pick_runner fallback above.
  cd "$SRC" || exit 3
  exec nice -n 15 ionice -c3 "$@"
fi

# PATH order matters: the PINNED toolchain is /usr/local/bin (role 79). A
# hand-installed ~/.bun/bin must never come first — it would shadow the pinned
# bun for every dispatched command while the role's absolute-path probe still
# read back the pinned one, so the drift would be invisible. Go lives in
# /usr/local/go/bin; the inherited PATH is a last resort only.
REMOTE_PATH="/usr/local/go/bin:/usr/local/bin:\$PATH"

# TS/Node trees arrive without node_modules (rsync excludes it), so install once on
# the runner before the real command. Skip with BUILD_OFFLOAD_SKIP_INSTALL=1.
if [ "${BUILD_OFFLOAD_SKIP_INSTALL:-0}" != "1" ] && \
   ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" "test -f '$RDIR/package.json'" 2>/dev/null; then
  echo "build-offload: bun install on runner" >&2
  # Do NOT silently downgrade a frozen install: a plain `bun install` can rewrite
  # bun.lock, and --sync-back would then copy the modified lock into the caller's
  # worktree (dirty tree -> deploy refusal). Only a tree with NO lockfile may use
  # the non-frozen form; a failed frozen install is a hard failure instead.
  if ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" \
      "test -f '$RDIR/bun.lock' -o -f '$RDIR/bun.lockb'"; then
    if ! ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" \
        "PATH=$REMOTE_PATH hermes-build-run '$RDIR' bun install --frozen-lockfile"; then
      echo "build-offload: frozen bun install failed on runner; refusing the non-frozen fallback (it would rewrite bun.lock)" >&2
      exit 4
    fi
  else
    if ! ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" \
        "PATH=$REMOTE_PATH hermes-build-run '$RDIR' bun install"; then
      echo "build-offload: bun install failed on runner" >&2
      exit 4
    fi
  fi

  # `dist/` is excluded from the rsync, so workspace packages that import each
  # other through their built entry points are absent until the tree is built.
  # Without this the suite fails at COLLECTION time (missing @cashu/coco-*),
  # which reads as red but is a harness artifact. Run the repo's own
  # workspace-build script when it has one — and fail the offload if it fails,
  # rather than running the requested command against a half-built tree (the
  # discarded return code read as a clean harness when it was a red one).
  if ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" \
      "python3 -c \"import json,sys;print('yes' if '${BUILD_OFFLOAD_SETUP_SCRIPT:-build:test:core}' in json.load(open('$RDIR/package.json')).get('scripts',{}) else 'no')\"" 2>/dev/null | grep -q yes; then
    echo "build-offload: workspace build on runner (${BUILD_OFFLOAD_SETUP_SCRIPT:-build:test:core})" >&2
    if ! ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" \
        "PATH=$REMOTE_PATH hermes-build-run '$RDIR' bun run ${BUILD_OFFLOAD_SETUP_SCRIPT:-build:test:core}"; then
      echo "build-offload: workspace build (${BUILD_OFFLOAD_SETUP_SCRIPT:-build:test:core}) failed on runner" >&2
      exit 5
    fi
  fi
fi

CMD_Q="$(printf '%q ' "$@")"
set +e
ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" \
  "PATH=$REMOTE_PATH hermes-build-run '$RDIR' $CMD_Q"
rc=$?
set -e

if [ "$SYNC_BACK" = 1 ]; then
  rsync -aHAX --exclude '.venv' --exclude 'node_modules' \
    -e "$SSH_STR" "$HOST:$RDIR/" "$SRC/" || true
fi
ssh "${SSH_ARGS[@]}" -i "$KEY" "$HOST" "rm -rf '$RDIR'" >/dev/null 2>&1 || true
exit "$rc"
