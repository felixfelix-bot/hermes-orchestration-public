#!/usr/bin/env bash
# router_bench_test.sh — gateway-side dispatcher for router tests.
#
# Runs on the ELECTED `router-bench-gateway` (fleet host reachable from the
# ngit-ci coordinator and from the test targets). Invoked by the backend repo's
# router-test workflow after it SSHes to the gateway.
#
# Responsibilities:
#   * gate PR runs on BOTH the Kalman resource gate and the lab gate;
#     `main` runs regardless (still serialized by the workflow concurrency).
#   * select a LAB VENUE and targets: PR -> lab only; main -> lab + physical.
#   * run the framework suite and report which venue/target was used.
#
# Lab venues (2026-10-06): the suite can run on either
#   bare — node-f, framework QEMU on the host (`router-vm-smoke.sh`), or
#   lxd  — node-e, the OpenWrt suite inside the `router-lab` LXD VM
#          (`openwrt_lab_run.sh`, restores the immutable `base` snapshot).
# Selection:
#   ROUTER_BENCH_LAB=bare|lxd|auto   (default auto)
#   ROUTER_BENCH_LAB_ORDER="bare lxd" (auto tries these in order)
# Each venue is health-gated on the host itself and serialized with flock (the
# LXD venue restores `base` per run, so it must not run concurrently).
#
# Usage:
#   router_bench_test.sh --event push|pr --ref REF --commit SHA \
#       [--target auto|lab|physical|both] [--lane readonly|mutating] \
#       [--paid false|true] [--results-dir DIR]
set -euo pipefail

EVENT=push; REF=main; COMMIT=""; TARGET=auto; LANE=readonly; PAID=false; DRY=0
RESULTS="${HOME}/reports/router-test"
while [ $# -gt 0 ]; do
  case "$1" in
    --event) EVENT="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --commit) COMMIT="$2"; shift 2 ;;
    --target) TARGET="$2"; shift 2 ;;
    --lane) LANE="$2"; shift 2 ;;
    --paid) PAID="$2"; shift 2 ;;
    --results-dir) RESULTS="$2"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
mkdir -p "$RESULTS"
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$RESULTS/$TS"
mkdir -p "$OUT"
log() { echo "[router-bench] $*" | tee -a "$OUT/log"; }

# Config-as-code (role 65): venue list + selection knobs.
RBE="${ROUTER_BENCH_ENV:-$HOME/.hermes/bot/router_bench.env}"
[ -f "$RBE" ] && . "$RBE"

FW="${ROUTER_BENCH_FRAMEWORK_DIR:-$HOME/src/physical-router-test-automation}"
BENCH_IP="${ROUTER_BENCH_PHYSICAL_IP:-192.0.2.1.1}"
RES_GATE="${ROUTER_BENCH_RESOURCE_GATE:-$HOME/.hermes/scripts/resource_gate.py}"

# ── lab venues ──────────────────────────────────────────────────────────────
LAB_VENUE="${ROUTER_BENCH_LAB:-auto}"           # bare | lxd | auto
LAB_ORDER="${ROUTER_BENCH_LAB_ORDER:-bare lxd}" # order auto tries

venue_host() {
  case "$1" in
    bare) echo "${ROUTER_BENCH_LAB_HOST:-fleet@192.0.2.2.20}" ;;
    lxd)  echo "${ROUTER_BENCH_LXD_HOST:-fleet@192.0.2.2.21}" ;;
  esac
}
venue_fallback() {
  case "$1" in
    bare) echo "${ROUTER_BENCH_LAB_HOST_FALLBACK:operator@example.com}" ;;
    lxd)  echo "${ROUTER_BENCH_LXD_HOST_FALLBACK:operator@example.com}" ;;
  esac
}
# Reach a lab host over LAN, falling back to FIPS (IPs churn; names don't).
lab_ssh() {
  local h="$1" f="$2"; shift 2
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$h" "$@" 2>/dev/null \
    || ssh -o BatchMode=yes -o ConnectTimeout=10 "$f" "$@"
}
lab_gate() {
  lab_ssh "$(venue_host "$1")" "$(venue_fallback "$1")" \
    "python3 ~/.hermes/scripts/openwrt_lab_gate.py" >/dev/null 2>&1
}
# pick_lab_for_run — stateless: forced venue, else the first gate-green venue in
# the order, else the first configured (best effort for `main`, not gated).
pick_lab_for_run() {
  local k
  if [ "$LAB_VENUE" != auto ]; then echo "$LAB_VENUE"; return 0; fi
  for k in $LAB_ORDER; do lab_gate "$k" && { echo "$k"; return 0; }; done
  set -- $LAB_ORDER; echo "$1"
}
# select_lab — the venue for ONE run. With `auto`, round-robin across the
# gate-green venues so BOTH labs (bare node-f + LXD node-e) are used and neither is
# overloaded (a persisted counter rotates the choice). Cached so the PR gate and
# the run agree. Forced venue bypasses rotation.
SELECTED_VENUE=""
select_lab() {
  [ -n "$SELECTED_VENUE" ] && { echo "$SELECTED_VENUE"; return 0; }
  if [ "$LAB_VENUE" != auto ]; then SELECTED_VENUE="$LAB_VENUE"; echo "$SELECTED_VENUE"; return 0; fi
  local k green=()
  for k in $LAB_ORDER; do lab_gate "$k" && green+=("$k"); done
  if [ ${#green[@]} -eq 0 ]; then set -- $LAB_ORDER; green=("$1"); fi
  local state="$HOME/.hermes/bot/router_bench_lab.rr" idx=0
  [ -f "$state" ] && idx=$(cat "$state" 2>/dev/null || echo 0)
  case "$idx" in ''|*[!0-9]*) idx=0 ;; esac
  SELECTED_VENUE="${green[$((idx % ${#green[@]}))]}"
  echo $((idx + 1)) > "$state" 2>/dev/null || true
  echo "$SELECTED_VENUE"
}
venue_run() {  # venue_run <kind> <outfile>
  local k="$1" out="$2" h f cmd
  h=$(venue_host "$k"); f=$(venue_fallback "$k")
  case "$k" in
    bare) cmd="cd ~/src/physical-router-test-automation && BACKEND=${BACKEND:-go} TIER=${TIER:-smoke} ./scripts/router-vm-smoke.sh" ;;
    # The LXD venue runs the FRAMEWORK (not the router REF) inside the VM, and
    # needs the pinned framework ref (the inline-deploy patch's base). Using the
    # router REF here would check out a ref the patch can't apply to.
    lxd)  cmd="OPENWRT_LAB_ALLOW_FETCH=1 ~/.hermes/scripts/openwrt_lab_run.sh --backend ${BACKEND:-go} --tier ${TIER:-smoke} --target-kind commit --target-ref ${ROUTER_BENCH_LXD_FRAMEWORK_REF:-a09e41c5393773f06761e6d0a9a73995315cd76a}" ;;
    *) log "unknown lab venue '$k'"; return 2 ;;
  esac
  # flock serializes per venue (LXD restores `base` per run).
  lab_ssh "$h" "$f" "flock -w 3600 /tmp/router-bench-${k}.lock bash -lc $(printf '%q' "$cmd")" >>"$out" 2>&1
}

log "event=$EVENT ref=$REF commit=${COMMIT:-?} target=$TARGET lane=$LANE paid=$PAID venue=$LAB_VENUE"

# ── gates ───────────────────────────────────────────────────────────────────
gate_resource() { [ -x "$RES_GATE" ] || [ -f "$RES_GATE" ] || return 0; python3 "$RES_GATE" >/dev/null 2>&1; }

# --dry-run: resolve the venue + report both gates, run nothing (ops/debug).
if [ "$DRY" = 1 ]; then
  v="$(pick_lab_for_run)"
  echo "router-bench dry-run: selected_venue=$v host=$(venue_host "$v") fallback=$(venue_fallback "$v")"
  for k in $LAB_ORDER; do
    if lab_gate "$k"; then echo "  gate[$k]=green ($(venue_host "$k"))"; else echo "  gate[$k]=red ($(venue_host "$k"))"; fi
  done
  echo "  resource_gate=$(gate_resource && echo green || echo red)"
  exit 0
fi

PR_VENUE="$(select_lab)"
if [ "$EVENT" = pr ]; then
  if gate_resource && lab_gate "$PR_VENUE"; then
    log "gates: resource=green lab[$PR_VENUE]=green -> PR run allowed"
  else
    log "gates: resource=$(gate_resource && echo green || echo red) lab[$PR_VENUE]=$(lab_gate "$PR_VENUE" && echo green || echo red) -> PR run SKIPPED (main-only under low resources)"
    echo '{"run":false,"reason":"gates-red-under-low-resources"}' > "$OUT/result.json"
    exit 0
  fi
fi

# ── target selection ────────────────────────────────────────────────────────
reachable() { timeout 5 bash -c "echo > /dev/tcp/$1/22" 2>/dev/null; }
targets=()
case "$TARGET" in
  lab) targets=(lab) ;;
  physical) targets=(physical) ;;
  both) targets=(lab physical) ;;
  auto)
    if [ "$EVENT" = pr ]; then targets=(lab)
    else targets=(lab); reachable "$BENCH_IP" && targets+=(physical); fi ;;
esac
log "targets selected: ${targets[*]}"

# ── run ─────────────────────────────────────────────────────────────────────
RC=0
USED=()
for t in "${targets[@]}"; do
  if [ "$t" = lab ]; then
    venue="$(select_lab)"
    log "running lab suite on venue=$venue host=$(venue_host "$venue")"
    if venue_run "$venue" "$OUT/lab.log"; then
      USED+=("lab:$venue"); else RC=1; USED+=("lab:$venue(FAIL)"); fi
  fi
  if [ "$t" = physical ]; then
    log "running physical suite on bench $BENCH_IP"
    if [ "$PAID" = true ]; then PAIDFLAG=(); else PAIDFLAG=(--no-paid); fi
    if (cd "$FW" && ./scripts/test-pr.sh --branch "$REF" --router tollgate-7TJZ \
          --backend "${BACKEND:-go}" "${PAIDFLAG[@]}") >>"$OUT/physical.log" 2>&1; then
      USED+=("physical:tollgate-7TJZ"); else RC=1; USED+=("physical:tollgate-7TJZ(FAIL)"); fi
  fi
done

cat > "$OUT/result.json" <<EOF
{"run":true,"event":"$EVENT","ref":"$REF","commit":"$COMMIT",
 "lane":"$LANE","paid":$PAID,"targets_used":"${USED[*]:-none}","rc":$RC}
EOF
log "done rc=$RC targets_used=${USED[*]:-none} results=$OUT"
exit "$RC"
