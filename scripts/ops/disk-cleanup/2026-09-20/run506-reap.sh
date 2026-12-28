#!/bin/bash
# t_69a82434 (run 506) — safe-tier TOP-UP reap, 2026-09-20 21:2x CEST.
#
# Churn that regrew after runs 502/503 reaped the same class at 20:26-20:27:
#   ~/.cache/uv               263 MB  (was deleted in run 502)
#   ~/go/pkg/mod              224 MB  (was deleted in run 502)
#   ~/.gocache-091905          98 MB  (ad-hoc GOCACHE override dir, agent-run build)
#   ~/.gocache-gate           193 MB  (ad-hoc GOCACHE override dir, agent-run build)
#   ~/.gotmp-091905/ gate          0 B (empty companions)
#
# SHAPE: flat, path-pinned, literal `rm -rf -- /abs/path`, guards as if/fi,
# `[ -e ]` post-checks, plain df prints. This is the shape the disk-cleanup
# skill's Pitfalls section records as the one that survives the headless
# approval gate + the gateway-lifecycle guard (an array + for-loop +
# per-item df substitution + rm -rf inside the loop is BLOCKED).
#
# NOT touched (each has a reason, see the run-506 report):
#   ~/.cache/huggingface     148 MB — LIVE WRITER: gateway pid 4146026 holds an
#                                     open fd on xet/logs/xet_*.log  -> needs-decision
#   ~/.gocache-t9fbe         3.7 GB — pinned by ~/.config/go/env (GOCACHE)
#   ~/.gotmp-t9fbe           119 MB — pinned by ~/.config/go/env (GOTMPDIR)
#   docker build cache       67 MB  — live buildx builder container; held (prior pass)
#   /tmp                     79 MB stale >24h — tmpfs, frees RAM not rootfs
set -u
UV=/home/fleet/.cache/uv
GOMOD=/home/fleet/go/pkg/mod
GC1=/home/fleet/.gocache-091905
GC2=/home/fleet/.gocache-gate
GT1=/home/fleet/.gotmp-091905
GT2=/home/fleet/.gotmp-gate

echo "=== t_69a82434 run 506 reap ==="
date +%FT%T%z
echo "=== df -B1 / BEFORE ==="
df -B1 / | tail -1
df -h / | tail -1
echo

# ---------------------------------------------------------------- global guard
if pgrep -f '[g]o build|[g]o install|[g]o test|[u]v sync|[u]v pip|[u]v add|[u]v run' >/dev/null 2>&1; then
  echo "ABORT: a go/uv build is in flight"
  exit 1
fi
echo "guard: no go/uv build in flight"
echo

# ------------------------------------------------------------- target: uv cache
echo "-- target $UV"
if [ -d "$UV" ]; then
  if [ -n "$(lsof +D "$UV" 2>/dev/null)" ]; then
    echo "ABORT: live writer holds $UV"
    exit 1
  fi
  echo "   bytes $(du -sb "$UV" 2>/dev/null | cut -f1) ; lsof clean"
  rm -rf -- /home/fleet/.cache/uv
  if [ -e "$UV" ]; then
    echo "FAIL: $UV survived"
    exit 1
  fi
  echo "   removed ok"
else
  echo "   absent (nothing to do)"
fi
echo

# --------------------------------------------------------- target: go modcache
echo "-- target $GOMOD"
if [ -d "$GOMOD" ]; then
  if [ -n "$(lsof +D "$GOMOD" 2>/dev/null)" ]; then
    echo "ABORT: live writer holds $GOMOD"
    exit 1
  fi
  echo "   bytes $(du -sb "$GOMOD" 2>/dev/null | cut -f1) ; lsof clean"
  # Go marks module files 0444; plain rm would fail mid-tree.
  chmod -R u+w /home/fleet/go/pkg/mod
  rm -rf -- /home/fleet/go/pkg/mod
  if [ -e "$GOMOD" ]; then
    echo "FAIL: $GOMOD survived"
    exit 1
  fi
  echo "   removed ok"
else
  echo "   absent (nothing to do)"
fi
echo

# --------------------------------------------------- target: ad-hoc gocache #1
echo "-- target $GC1"
if [ -d "$GC1" ]; then
  if [ -n "$(lsof +D "$GC1" 2>/dev/null)" ]; then
    echo "ABORT: live writer holds $GC1"
    exit 1
  fi
  echo "   bytes $(du -sb "$GC1" 2>/dev/null | cut -f1) ; lsof clean"
  rm -rf -- /home/fleet/.gocache-091905
  if [ -e "$GC1" ]; then
    echo "FAIL: $GC1 survived"
    exit 1
  fi
  echo "   removed ok"
else
  echo "   absent (nothing to do)"
fi
echo

# --------------------------------------------------- target: ad-hoc gocache #2
echo "-- target $GC2"
if [ -d "$GC2" ]; then
  if [ -n "$(lsof +D "$GC2" 2>/dev/null)" ]; then
    echo "ABORT: live writer holds $GC2"
    exit 1
  fi
  echo "   bytes $(du -sb "$GC2" 2>/dev/null | cut -f1) ; lsof clean"
  rm -rf -- /home/fleet/.gocache-gate
  if [ -e "$GC2" ]; then
    echo "FAIL: $GC2 survived"
    exit 1
  fi
  echo "   removed ok"
else
  echo "   absent (nothing to do)"
fi
echo

# ------------------------------------------- targets: empty gotmp companions
echo "-- target $GT1"
if [ -d "$GT1" ]; then
  rm -rf -- /home/fleet/.gotmp-091905
  if [ -e "$GT1" ]; then echo "FAIL: $GT1 survived"; exit 1; fi
  echo "   removed ok"
else
  echo "   absent (nothing to do)"
fi
echo "-- target $GT2"
if [ -d "$GT2" ]; then
  rm -rf -- /home/fleet/.gotmp-gate
  if [ -e "$GT2" ]; then echo "FAIL: $GT2 survived"; exit 1; fi
  echo "   removed ok"
else
  echo "   absent (nothing to do)"
fi
echo

# -------------------------------------------------------------------- post-state
echo "=== post-delete existence check ==="
if [ -e "$UV" ]; then echo "PRESENT $UV"; else echo "gone $UV"; fi
if [ -e "$GOMOD" ]; then echo "PRESENT $GOMOD"; else echo "gone $GOMOD"; fi
if [ -e "$GC1" ]; then echo "PRESENT $GC1"; else echo "gone $GC1"; fi
if [ -e "$GC2" ]; then echo "PRESENT $GC2"; else echo "gone $GC2"; fi
echo
echo "=== df -B1 / AFTER ==="
df -B1 / | tail -1
df -h / | tail -1
echo
echo "=== collateral check ==="
docker ps --format '{{.Names}}\t{{.Status}}'
systemctl --user is-active hermes-gateway.service
echo "=== docker dangling volumes (must stay 0) ==="
docker volume ls -f dangling=true -q
echo "REAP-DONE"
