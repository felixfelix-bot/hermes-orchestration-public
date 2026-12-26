# 92-ephemeral-buildbox

Pinned, reproducible Node + Bun toolchain for an **ephemeral** off-box build
host (the VPS at `inr2.cashu.exchange`). It carries the *same* build-dispatch
contract as `roles/79-build-runner`, so `scripts/fleet/build-offload.sh` treats
it as just another runner — but it is **not** a fleet node.

See `docs/PLAN-ephemeral-buildbox.md` and `docs/RUNBOOK-ephemeral-vps.md`.

## Why a separate role (and not 79)

`79-build-runner` provisions the *persistent* runners (`node-g`, `node-c`)
and is pinned by `tests/test_build_runner_role.py`. This host is **torn down and
rebuilt**, holds **no durable fleet identity**, and runs **no fleet roles**. It
is a capability-scoped big box, reached controller → box. Duplicating the small
toolchain contract keeps the tested role 79 untouched; the pinned versions and
checksums are kept in lockstep by the tests.

## What it installs

| item | where | why |
|---|---|---|
| Node.js `{{ build_runner_node_version }}` | `/usr/local/lib/nodejs-<ver>` + symlinks in `/usr/local/bin` | consistent runtime |
| Bun `{{ build_runner_bun_version }}` | `/usr/local/lib/bun-<ver>` + symlink in `/usr/local/bin` | the build tool for TS/Node repos |
| `hermes-build-run` | `/usr/local/bin` | serialized `flock` + `nice`/`ionice` build helper |
| `hermes-build-reap` | `/usr/local/bin` + hourly cron | reaps abandoned `/srv/hermes-build/<label>` stages |
| `/srv/hermes-build` | build root, `.lock` | the lock the helper serializes on |
| `~/ephemeral-buildbox-specs.json` | home | the discovered specs (nproc/mem/arch/virt/kernel) |

Every download is pinned by version **and** sha256; an unsupported architecture
or a missing checksum **fails closed**.

## Deploy / teardown

```bash
# bring up (controller: node-a; runs a mandatory --check first)
scripts/deploy.sh playbook-ephemeral-buildbox.yml --limit inr2

# prove it
ssh -i ~/.ssh/id_ephemeral_buildbox -p 22022 operator@example.com \
  '/usr/local/bin/node -v; /usr/local/bin/bun -v'

# teardown: revoke the key (remove from authorized_keys), delete the inventory
# line, destroy the VPS. Nothing else in the fleet holds a trust boundary to it.
```

Do **not** fold this into `playbook-governance.yml` (that play restarts
`zai-proxy`). A toolchain converge must not carry that blast radius.

## Relationship to the dispatcher

`build-offload.sh` lists this box in its `RUNNERS` array (preferred first: it is
the roomiest when idle). The picker is **first-fit with a live load/disk probe**;
if the box is busy, down, or lacks headroom the dispatch falls through to the
persistent runners (or runs locally under `nice`/`ionice`). The inventory group
`[ephemeral_runners]` and the `RUNNERS` array are kept in lockstep by
`tests/test_build_runner_role.py` + `tests/test_ephemeral_buildbox_role.py`.
