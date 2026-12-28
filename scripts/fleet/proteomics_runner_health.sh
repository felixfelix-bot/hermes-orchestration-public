#!/usr/bin/env bash
# Canonical source: scripts/fleet/proteomics_runner_health.sh (repo) — installed
# to BOTH ~/.hermes/scripts/ and the profile scripts dir by
# playbook-proteomics-runner.yml (the cron scheduler only resolves the latter).
#
# Why this exists: making offload the default path is useless if the runners rot
# silently. A laptop gets reimaged, R is removed, the versioned library is
# deleted — and every "offloaded" job quietly falls back to a local nice/ionice
# run on the saturated Hermes host again. This probe is the drift guard.
#
# Output contract (no_agent cron, deliver=origin):
#   * healthy            -> NOTHING on stdout
#   * any runner broken  -> one report, then nothing
#   * ALWAYS exit 0      -> a non-zero exit is delivered by the scheduler as a
#     scary "Cron failed" push no matter what was printed, so the exit code is
#     reserved for "this probe could not run at all" and even that is normal.
#
# Runner list must match [proteomics_runners] in inventory.ini (enforced by
# tests/test_proteomics_runner_role.py).
set -uo pipefail
trap 'exit 0' EXIT

SSH_BIN="${PROTEOMICS_HEALTH_SSH:-ssh}"
SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)
SPEC_OVERRIDE="${PROTEOMICS_HEALTH_RUNNERS:-}"

# The declared R series comes from the SAME rendered desired-state file the
# dispatcher reads — never a literal here, or the pin lives in two places and the
# guard starts lying the first time one of them is bumped (it already did: this
# file hard-coded 4.5 while the CRAN repo had moved the hosts to R 4.6.1).
ENV_FILE="${PROTEOMICS_OFFLOAD_ENV:-$HOME/.hermes/proteomics-offload.env}"
if [ -r "$ENV_FILE" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi
R_SERIES="${PROTEOMICS_R_SERIES:-}"

# name|user@host|key
RUNNERS=(
  "node-g|fleet@192.0.2.2.25|/home/fleet/.ssh/id_ed25519"
  "node-f|fleet@192.0.2.2.20|/home/fleet/.ssh/id_ed25519"
  "node-e|fleet@192.0.2.2.21|/home/fleet/.ssh/id_ed25519"
)

# The remote contract: exactly "PROTEO_OK ..." or "PROTEO_BAD <detail>".
# Deliberately checks loadability of the packages the pipeline actually needs
# (installed is not loadable — node-f/node-b both had R without STRINGdb or
# ComplexHeatmap) plus the pieces the dispatcher depends on: the versioned
# library, the venv (for pytest) and the lock file (for flock).
PROBE='
set -u
RSCRIPT=$(command -v Rscript || true)
[ -n "$RSCRIPT" ] || { echo "PROTEO_BAD no-Rscript"; exit 0; }
LIB=$(ls -d /srv/hermes-proteomics/r-libs/*/ 2>/dev/null | tail -1)
[ -n "$LIB" ] || { echo "PROTEO_BAD no-versioned-r-library"; exit 0; }
[ -f /srv/hermes-proteomics/.lock ] || { echo "PROTEO_BAD no-lock-file"; exit 0; }
[ -x /srv/hermes-proteomics/venv/bin/pytest ] || { echo "PROTEO_BAD no-venv-pytest"; exit 0; }
MISS=$("$RSCRIPT" --vanilla -e "lib<-commandArgs(TRUE)[1]; .libPaths(c(lib,.libPaths())); p<-c(\"ggplot2\",\"ggrepel\",\"igraph\",\"patchwork\",\"ComplexHeatmap\",\"clusterProfiler\",\"STRINGdb\",\"rrvgo\",\"EnhancedVolcano\",\"org.Hs.eg.db\"); cat(paste(p[!vapply(p, requireNamespace, logical(1), quietly=TRUE)], collapse=\",\"))" "$LIB" 2>/dev/null)
[ -z "$MISS" ] || { echo "PROTEO_BAD missing=$MISS"; exit 0; }
VER=$("$RSCRIPT" --vanilla -e "cat(as.character(getRversion()))" 2>/dev/null)
echo "PROTEO_OK r=$VER lib=$LIB"
'

report=""
problems=0
while IFS= read -r spec; do
  [ -n "$spec" ] || continue
  IFS='|' read -r name host key <<<"$spec"
  res="$("$SSH_BIN" "${SSH_OPTS[@]}" -i "$key" "$host" "$PROBE" 2>/dev/null || true)"
  case "$res" in
    PROTEO_OK*)
      # The runner's own probe reports the version; the SERIES judgement belongs
      # here, against the declared pin, so a host that quietly moves to another R
      # release is reported instead of silently producing different figures.
      ver="${res#*r=}"; ver="${ver%% *}"
      if [ -n "$R_SERIES" ] && [ -n "$ver" ]; then
        case "$ver" in
          "$R_SERIES"*) : ;;
          *)
            problems=$((problems + 1))
            report="${report}  ${name}: R ${ver} is off the declared series ${R_SERIES} (re-converge, or bump the pin)
" ;;
        esac
      fi ;;
    "")
      problems=$((problems + 1))
      report="${report}  ${name}: unreachable from the controller (ssh failed)
" ;;
    *)
      problems=$((problems + 1))
      report="${report}  ${name}: ${res}
" ;;
  esac
done < <(if [ -n "$SPEC_OVERRIDE" ]; then printf '%s\n' "$SPEC_OVERRIDE"; else printf '%s\n' "${RUNNERS[@]}"; fi)

if [ "$problems" -gt 0 ]; then
  echo "proteomics offload path degraded: ${problems} runner(s) cannot run the pipeline, so heavy jobs fall back to a local nice/ionice run on the Hermes host."
  printf '%s' "$report"
  echo "Fix: scripts/deploy.sh playbook-proteomics-runner.yml (see docs/PROTEOMICS-RUNNER.md)"
fi
