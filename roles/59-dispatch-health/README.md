# Role 59 — dispatch-health

In-gateway dispatch configuration and the parking-lot guard.

Dispatch is gateway-resident (`kanban.dispatch_in_gateway: true`); the legacy
standalone `hermes-dispatch.service` is **not** the dispatch path (role 11
removed its probe). What actually parks the board is the headroom governor's
`target_workers` cap saturating against running workers. This role makes that
state visible (`dispatch_health_check.py`, logged every 15 min by
`dispatch-health.timer`) and ships the price-based dispatch gate + headroom
policy as config-as-code.

Playbook: `playbook-dispatch.yml` (`make deploy-dispatch`),
also pulled in by `playbook-node.yml`.

## Role variables

| var | default | meaning |
|-----|---------|---------|
| `fleet_dispatch_claim_guard` | `false` | Arms the cross-node dispatch-claim guard (the gateway drop-in's `KANBAN_SPAWN_CLAIM_CMD`). **OFF by default — see below.** |
| `dispatch_restart_gateway` | `true` | Whether the drop-in change may restart `hermes-gateway.service`. Set `false` to render without restarting. |
| `dispatch_require_gateway` | `true` | Fail the role if `dispatch_in_gateway` is not `true`. |
| `dispatch_budget_optional` | `false` | Skip the `dispatch_budget.yaml` presence gate. |
| `dispatch_headroom_optional` | `false` | Skip the `dispatch_headroom.yaml` presence gate. |
| `fleet_node` | `inventory_hostname` | Node name written into `FLEET_NODE` (and, when the guard is on, `--node`). |

## The cross-node dispatch-claim guard is OFF by default (D-174)

The gateway drop-in
(`~/.config/systemd/user/hermes-gateway.service.d/10-fleet-claim.conf`) always
sets `FLEET_NODE`. When `fleet_dispatch_claim_guard: true` it *also* exports
`KANBAN_SPAWN_CLAIM_CMD`, which makes the agent call
`kanban_git.py claim <board> <task_id> --node <node>` before spawning a worker.

**It must stay off until the agent-side fix is deployed.** With that variable
set, `hermes_cli/kanban_db.py:_cross_node_claim_allows` raises
`TypeError: replace() argument 2 must be str, not None` (the dispatcher calls it
with `board=None`), so **every dispatch tick claims a card and then dies before
spawning it**. Cards stick in `running` with dead pids, get reclaimed as
"reclaim backoff (dead worker pid)", and the whole board — plus every
dispatch-driven cron on the node — starves. The function's own contract is
"fail-open on error: the guard must never wedge dispatch"; today it does the
opposite.

The guard is only a *courtesy* cross-node double-claim check: the SQLite DB
already serialises claims (`claim_lock`, `claim_expires`, `worker_pid` + the
crashed-claim reclaim path). Disarming it loses nothing but the courtesy check.

Decision record: `DECISIONS.md` **D-174**. Sibling fork fix: hermes-agent
kanban card *"FLEET DISPATCH OUTAGE: cross-node claim guard raises
TypeError(board=None)"*.

### Re-enabling (one flag, after the fix is merged AND deployed)

Nothing in the role needs editing — only the flag. Pick one scope:

* **Per node** — set the flag on the host line in `inventory.ini`, e.g.

  ```ini
  [hermes]
  node-b ansible_host=... fleet_dispatch_claim_guard=true
  ```

  (or in a `group_vars/<group>.yml` / `host_vars/<host>.yml` file for that
  host or group, without touching the role default.)

* **Fleet-wide** — flip `fleet_dispatch_claim_guard: false` to `true` in
  `defaults/main.yml`.

Then converge role 59 (`make deploy-dispatch` / `scripts/deploy.sh
playbook-dispatch.yml --limit '<node>'`). The drop-in changes, `daemon_reload`
runs, and the gateway restarts unless `dispatch_restart_gateway=false`.

## Verifying the rendered drop-in

The drop-in task is tagged `fleet_claim_dropin`, so it can be rendered without
running the rest of the role:

```bash
# guard OFF (default): the claim Environment line must be ABSENT from the diff
ansible-playbook -i inventory.ini playbook-dispatch.yml --check --diff \
  --tags fleet_claim_dropin -e fleet_dispatch_claim_guard=false

# guard ON: the claim Environment line must be PRESENT
ansible-playbook -i inventory.ini playbook-dispatch.yml --check --diff \
  --tags fleet_claim_dropin -e fleet_dispatch_claim_guard=true
```

`FLEET_NODE` appears in both renderings. Contract tests:
`tests/test_role59_dispatch_claim_guard.py`.
