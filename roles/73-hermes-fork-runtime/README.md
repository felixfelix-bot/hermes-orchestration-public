# 73-hermes-fork-runtime

Keeps a node's Hermes runtime on the **fleet fork** and makes that survive the
gateway's self-update and any runtime reconcile. Motivated by the node-f gateway
migration, where three things were fixed by hand and kept drifting:

1. **ExecStart re-pin** — the gateway self-updater rewrites the base unit to the
   bundled stub (`~/.hermes/bin/hermes`), which lacks the fork's modules
   (`No module named 'yaml'`). This role ships a drop-in
   (`systemd/hermes-gateway.service.d/00-exec-fork-runtime.conf`) whose
   `ExecStart` a self-update cannot override.
2. **Launcher** — `~/.local/bin/hermes` is repointed at the fork venv.
3. **Placement gate** — `patches/hermes-agent/max-headroom-placement.patch` is
   applied to `~/.hermes/hermes-agent` idempotently via
   `scripts/fleet/placement_gate_patch.py` (already-applied is a clean no-op).

## Gating
- `hermes_fork_runtime_enabled` (default `true`) — whole role.
- `hermes_fork_apply_placement_patch` (default `true`) — the patch step.
- `hermes_fork_restart_gateway` (default `true`) — restart on exec change.

Set `hermes_fork_runtime_enabled=false` in inventory/group_vars for a node that
runs the managed (non-fork) runtime (e.g. one tracking the upstream line).

## Verify
```bash
systemctl --user show hermes-gateway.service -p ExecStart
python3 ~/hermes-orchestration/scripts/fleet/placement_gate_patch.py \
  --dir ~/.hermes/hermes-agent \
  --patch ~/hermes-orchestration/patches/hermes-agent/max-headroom-placement.patch --status
```
