# 51-routstrd-lane

The **routstrd buy lane** — the local routstr daemon the flat router uses as a
provider (`routstrd`, `127.0.0.1:8008`) — as a managed, boot-enabled service,
plus the **funding-guard cron restored as config-as-code**.

## Why this role exists

The lane was a **stray, hand-started process**. Three things were therefore not
reproducible:

| Gap | Before | Now |
|---|---|---|
| Comes back after reboot | no (a shell started it once; it was reparented to `systemd --user` with no unit) | `routstrd.service` (user scope), `enabled`, `WantedBy=default.target` + linger |
| Only one instance | no (a `routstrd start`/hand start would race the port and the Cashu wallet) | `ExecStartPre` guard **refuses** to start if anything else holds the port |
| Wallet is the migrated one | implicit (`ROUTSTRD_WALLET_DIR` unset → default `~/.routstrd/wallet`; legacy `~/.cocod/coco.db` is now a **0-byte** file) | both `ROUTSTRD_DIR` and `ROUTSTRD_WALLET_DIR` pinned in the unit |
| Wallet stays funded | funding guard cron retired 2026-09-20 | cron entry restored (built-in `cron` module, `name: routstrd-funding-guard`) |

## Design decisions

### Service type: USER systemd (`systemctl --user`)

Chosen because that is how the router-adjacent service on this node is already
managed: role 29 (`29-live-router`) installs
`~/.config/systemd/user/zai-proxy.service` and role 30 enables linger. Matches
the existing reload path (`systemctl --user daemon-reload`), needs no root, and
`%h` keeps the unit correct on nodes whose HOME is not `fleet`
(node-c / node-d run as `debian`).

Consequences handled explicitly:

* **linger** — a user unit only starts at boot with `loginctl enable-linger`.
  The role checks and enables it (role 30 does the same for the dispatcher),
  otherwise "comes back by itself after a reboot" would be silently false.
* **`home_dir`** for every path, not `ansible_env.HOME`:
  `playbook-live-router.yml` runs with `gather_facts: false` where the latter is
  undefined (same convention and caveat as role 29).
* **`%h` in the environment lines** (`HOME`, `ROUTSTRD_DIR`,
  `ROUTSTRD_WALLET_DIR`, `PATH`) so nothing is hardcoded to one user.

### Mount ordering: resolved, never guessed

`~/.bun` is a symlink into an external mount, and **both** the bun binary and
the routstrd package resolve inside it. The role resolves it at converge time:

```
readlink -f ~/.bun            -> /mnt/node-b-lexar/cw-offload/bun
findmnt -no TARGET -T <that>  -> /mnt/node-b-lexar
readlink -f ~/.bun/bin/routstrd -> .../node_modules/routstrd/dist/index.js
                                 -> .../node_modules/routstrd/dist/daemon/index.js
```

and templates `RequiresMountsFor={{ mount }} {{ real_dir }}` into the unit. The
`*_fallback` values in `defaults/main.yml` are used only if resolution fails, so
a converge never dies on an unmounted filesystem.

Verified on this host (2026-09-26) that `RequiresMountsFor=` in a **user** unit
is real and not a no-op: the user manager exposes `mnt-node-b\x2dlexar.mount` as a
loaded, active mount unit and a probe unit with that line started cleanly
(`rc=0`).

### Single-instance guard (`ExecStartPre`)

`scripts/fleet/routstrd_lane_guard.sh` is installed to
`$HERMES_HOME/scripts/` and wired as `ExecStartPre`. If a process that does not
belong to `routstrd.service` holds the port, the unit **fails to start** and the
guard prints the pid, cgroup, cmdline and the exact remediation:

```
guard: REFUSING to start a second routstrd instance — port 8008 is held by a process
guard: that does not belong to routstrd.service:
  pid=2197125  cgroup=/user.slice/user-1001.slice/operator@example.com/app.slice/init.scope
    cmd: bun /mnt/.../routstrd/dist/daemon/index.js --port 8008 --host 127.0.0.1
guard: remediation (operator/manager decision, one of):
guard:   /home/fleet/.hermes/scripts/routstrd_lane_guard.sh --reclaim --port 8008
```

`--reclaim` is **opt-in** (`routstrd_lane_reclaim_stray`, default `false`) because
killing is destructive: it only ever terminates a pid whose cmdline matches the
routstrd daemon entry and whose cgroup is not the unit's own. `--status` and
`--reclaim --dry-run` are read-only diagnostics.

Refusing **and bounding the retry** is deliberate: the 2026-09-20 park recorded a
restart-loop counter of **27753** — an unbounded `Restart=always` on a unit that
could not succeed. The unit sets `StartLimitIntervalSec` / `StartLimitBurst`, so
a blocked lane stops retrying and goes to `failed` instead of burning a loop.

`Type=simple` runs the daemon entrypoint directly (`bun
.../dist/daemon/index.js`), **not** `routstrd start` — that command double-forks a
background daemon, which would make the parent exit immediately and the unit
flap. It is also verbatim how the stray was invoked, so supervision changes
nothing about runtime behaviour. `KillMode` stays at the default
`control-group`, so the `cocod` wallet child the daemon spawns is torn down with
it and a restart never leaves two wallet holders.

### Funding guard cron: the mechanism reused

The built-in `cron` module with a stable `name`, exactly like role 46's
"System crontab (config-as-code)" burn-attribution entry — that is the repo's
existing mechanism for the **user crontab** (`state/crontab.txt` is only a
snapshot written by `state_sync`, and `state/fleet/cron_desired_state.json`
converges the *Hermes* `jobs.json`, so neither is the right place for this
entry). `name: routstrd-funding-guard` produces the `#Ansible: routstrd-funding-guard`
marker the retired line carries, so the module dedups by name and a second run is
a no-op.

```
{{ */5 }} * * * * /home/fleet/merchant-routing-engine/scripts/routstrd_funding_guard.py >> /home/fleet/merchant-routing-engine/logs/routstrd_funding_guard.log 2>&1
```

The guard script **lives in another repo** (`merchant-routing-engine`) and is
being repointed to the new wallet by a different worker. This role only
*references* it: it never copies, forks or duplicates it, and it never writes
into that repo's tree (including `logs/` — the role warns if the log dir is
missing instead of creating it).

### What stays retired (on purpose)

Retired 2026-09-20 with the marker `RETIRED 2026-09-20 (parked routstr / dead
node-b)`:

| Entry | Status |
|---|---|
| `routstrd-funding-guard` | **restored** by this role (it is the one that keeps the live wallet funded) |
| `routstr-balance-collector` (`routstr_balance_cron.sh`) | **left retired** |
| `routstrd-balance-collector` (`routstrd_balance_cron.sh`) | **left retired** |

The two balance collectors are not restored here and must not be re-enabled by
this role: funding/balance visibility is now the guard's job plus the
merchant-routing-engine collectors that are already live
(`openrouter`/`neuralwatt`/`ppq`). `state/crontab.txt` keeps their commented
retirement lines; this role does not touch them.
`state/fleet/routstr_parked.json` records the un-park of `routstrd.service`
(owned by this role) while keeping the two tunnel units parked.

## Files

| Path | Role |
|---|---|
| `roles/51-routstrd-lane/defaults/main.yml` | every knob + the WHY |
| `roles/51-routstrd-lane/tasks/main.yml` | resolve mount → gate on presence → wallet dir, guard, unit, enable/start, assert, cron |
| `roles/51-routstrd-lane/templates/routstrd.service.j2` | the user unit |
| `roles/51-routstrd-lane/handlers/main.yml` | reload + restart-if-active |
| `scripts/fleet/routstrd_lane_guard.sh` | single-instance guard / reclaim / status |
| `playbook-live-router.yml` | router-adjacent deploy (same play as role 29) |
| `playbook.yml` | managers block, so a full converge brings the lane back |
| `state/fleet/routstr_parked.json` | un-park record |
| `tests/test_routstrd_lane_role.py` | static contract (unit/wallet/cron/playbooks) |
| `tests/run_routstrd_lane_idempotency.sh` | sandbox double-apply + unit render + `systemd-analyze verify` |

## Verification

```sh
# static contract
python3 -m pytest tests/test_routstrd_lane_role.py -q

# sandbox: renders the unit, runs systemd-analyze verify, applies the role twice
# against a throwaway HOME (service + crontab tasks gated OFF) and asserts run2
# reports changed=0 failed=0
bash tests/run_routstrd_lane_idempotency.sh

# syntax + read-only check run on the node that hosts the lane
ansible-playbook -i inventory.ini playbook-live-router.yml --syntax-check
scripts/deploy.sh playbook-live-router.yml --limit node-a --check --diff
```

## Pitfalls

* Do **not** switch `routstrd_lane_home` to `ansible_env.HOME` — `gather_facts:
  false` in `playbook-live-router.yml` makes it undefined.
* Do **not** set `routstrd_lane_reclaim_stray: true` fleet-wide: it kills
  processes. Reclaim by hand (`... --reclaim`) once, during the deploy that
  converts the stray into a managed unit.
* `RequiresMountsFor` only orders the start; it does not mount anything. If the
  autofs/sshfs mount is unreachable, the lane fails its `StartLimitBurst` and
  goes to `failed` — that is intended (bounded, visible) rather than a loop.
* `state/crontab.txt` is a snapshot of `crontab -l`; never hand-edit it to
  "restore" an entry. Add the entry to a role (this one) and let the snapshot
  catch up.
