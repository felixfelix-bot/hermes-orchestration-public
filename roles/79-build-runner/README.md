# 79-build-runner

Pinned, reproducible Node + Bun toolchain for the dedicated **off-box build
runners**. The runners exist so a heavy `go build -race` / `bun test` / `act` job
never competes with the gateway and the workers on the Hermes host
(`docs/PLAN-load-and-dispatch-2026-09-30.md`, "move builds off-box").

## Why this role exists

`scripts/fleet/build-offload.sh` ships a build tree to a runner and runs the
command there. On 2026-09-30 the runners had **Go but no bun/node**, so every
TS/Node repo — coco, plebeian, net4sats, hermes-orchestration — still built on the
loaded box, which is exactly what the incident plan's off-box step exists to
prevent.

The gap was bridged by hand (bun 1.4.2 + a distro node installed manually on
node-c and node-g during the evening of 2026-09-30). Hand-installed toolchains
are drift: nothing in this repo provisioned them, the two runners disagreed
(node 20.x vs 18.x), and neither `hermes-build-run` nor `build-offload.sh` existed
in the repo at all. This role is the reproducible replacement.

## What it installs

| item | where | why |
|---|---|---|
| Node.js `{{ build_runner_node_version }}` | `/usr/local/lib/nodejs` + symlinks in `/usr/local/bin` | consistent runtime on every runner |
| Bun `{{ build_runner_bun_version }}` | `/usr/local/lib/bun` + symlink in `/usr/local/bin` | the build tool for TS/Node repos |
| `hermes-build-run` | `/usr/local/bin` | serialized `flock` + `nice`/`ionice` build helper |
| `/srv/hermes-build` | build root, `.lock` | the lock the helper serializes on |

Every download is pinned by version **and** sha256 (verified against the upstream
`SHASUMS256.txt`). An architecture with no pinned checksum **fails closed** — a
runner never gets an unverified toolchain.

## Deploy

```bash
# all build runners
scripts/deploy.sh playbook-build-runner.yml
# one runner
scripts/deploy.sh playbook-build-runner.yml --limit node-g
```

Do **not** fold this into `playbook-governance.yml`: that play also runs
`29-live-router`, whose converge bounces `zai-proxy`, and whose gates are read at
import time. A toolchain converge must not restart the router.

The playbook has a second play (`hosts: managers`) that installs the
controller-side `build-offload.sh` from `scripts/fleet/` — the repo copy is the
source of truth; edit there and converge, never on the box.

## Prove it

```bash
# versions + build root, on the runner
ssh node-g 'honest probe: /usr/local/bin/node -v; /usr/local/bin/bun -v'

# end to end, from the controller
~/.hermes/scripts/build-offload.sh ~/worktrees/coco500-v2 bun test packages/core/test/unit
```

The role's last task reads both versions back and fails the converge if they do
not match the pins — installing is not proof, and a green install that resolves a
different binary is the failure mode the hand-installed toolchain had.

## Adding a runner

1. add the host to `[build_runners]` in `inventory.ini` (plus its `[hermes]` line),
2. add the exact host to the `RUNNERS` array in `scripts/fleet/build-offload.sh`,
3. `scripts/deploy.sh playbook-build-runner.yml --limit <host>`.

`tests/test_build_runner_role.py` fails if steps 1 and 2 disagree — a runner known
to inventory but not to the dispatcher (or the reverse) silently falls back to
building on the loaded box.
