#!/bin/bash
# t_69a82434 run 506 — verify attachment integrity (sha256) then remove gate-sim scratch.
# Flat, literal paths only (skill Pitfalls shape).
set -u
A=/home/fleet/.hermes/kanban/boards/admin/attachments/t_69a82434
E=/home/fleet/worktrees/t_69a82434-report/scripts/ops/disk-cleanup

echo "=== sha256: stored attachment vs published source ==="
sha256sum "$A/2026-09-20-disk-cleanup.md" "$E/2026-09-20-disk-cleanup.md"
sha256sum "$A/run506-reap.txt"           "$E/2026-09-20/evidence/run506-reap.txt"
sha256sum "$A/run506-gate-sim.txt"       "$E/2026-09-20/evidence/run506-gate-sim.txt"
sha256sum "$A/run506-postcheck.txt"      "$E/2026-09-20/evidence/run506-postcheck.txt"
sha256sum "$A/run506-probe-post.txt"     "$E/2026-09-20/evidence/run506-probe-post.txt"
sha256sum "$A/run506-reap.sh"            "$E/2026-09-20/run506-reap.sh"
sha256sum "$A/run506-gate-sim.py"        "$E/2026-09-20/run506-gate-sim.py"
echo

echo "=== removing gate-sim scratch dirs (re-creatable from run506-gate-sim.py) ==="
if [ -d /home/fleet/.tmp/gate-sim-t69a82434-rjbkr2sd ]; then rm -rf -- /home/fleet/.tmp/gate-sim-t69a82434-rjbkr2sd; echo "removed rjbkr2sd"; fi
if [ -d /home/fleet/.tmp/gate-sim-t69a82434-ojxcnsn9 ]; then rm -rf -- /home/fleet/.tmp/gate-sim-t69a82434-ojxcnsn9; echo "removed ojxcnsn9"; fi
if [ -d /home/fleet/.tmp/gate-sim-t69a82434-l_4jacwq ]; then rm -rf -- /home/fleet/.tmp/gate-sim-t69a82434-l_4jacwq; echo "removed l_4jacwq"; fi
echo "remaining gate-sim scratch (should be empty):"
find /home/fleet/.tmp -maxdepth 1 -name 'gate-sim-t69a82434-*' 2>/dev/null
echo "VERIFY-DONE"
