# 17-root-active

The **Hermes-root active role** (Phase U): any Hermes node can serve the LLM
proxy (and Buzz); the fleet agrees on one active node without a coordinator.

- **Node id**: `hermes_node_id = SHA-256(x-only ops pubkey)[:16]` — the same
  function FIPS uses for `node_addr` (`hermes_node_id.py`), from the node's Hermes
  ops identity. Independent of the FIPS transport root.
- **Election**: `hermes_root = min(hermes_node_id)` among heartbeats fresh within
  30 s (`fleet_root.py`). Deterministic; andre/whoever is the FIPS root is irrelevant.
- **Act**: `root_watch.py` (timer 10 s) — if root, serve (`zai-proxy` +
  `router-share-forward` on fips0); else forward `127.0.0.1:9099` to the root's
  fips address. Failover on root loss ≤ ~30 s.

## Rollout
- Config-as-code; enabled by `root_active_role`. **Do not enable the cutover
  until the proxy is validated on every node** (`playbook-root-validate.yml`).
- Retire `16-router-mesh` (static leader).

## U4 — root resource policy (protect LLM traffic)
The root is the LLM server, so it reserves headroom and wins CPU under
contention:
- **Worker cap** (`fleet_root.effective_cap`): the root's dispatched-worker
  target is `root_offload_max` (0) while ≥2 fresh peers exist, else 1 (a lone
  root still progresses). Non-root unchanged. Consumed by `fleet_heartbeat`
  (published as `is_root`/`active_cap`) and `fleet_scheduler._offload_max()`.
- **Priority** (`root_resource_policy`): `CPUWeight`/`IOWeight=1000` on the
  serving set — `zai-proxy`, `hermes-gateway`, `router-share-forward`,
  `decisions-responder`, `fleet-scheduler` — plus `Nice=-10` **only when the
  user can set it** (probed; an unappliable `Nice=` would fail the unit). Weights
  are the portable lever. Dispatched offload workers run at weight 50
  (`fleet_scheduler._wrap_cgroup`), i.e. ~20× in the LLM path's favour.
- **Drill:** `root_contention_drill.py` runs N hogs in a weight-50 scope and
  asserts proxy latency holds (`/v1/models`); part of the U3/U4 gate.
