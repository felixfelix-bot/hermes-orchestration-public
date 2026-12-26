# 72-hermes-runtime-uniform

Converges `~/.hermes/hermes-agent` to **one layout** on every `[hermes]` node:
a git checkout of `example-user/hermes-agent` at `fork/main`, editable-installed
into the node venv. This is what the primary (node-a) has, and what role
`51-repo-first` fast-forwards.

## Why

Runtime provisioning drifted across the fleet:

| layout | example | effect |
|--------|---------|--------|
| fork git checkout | node-a | role 51 fast-forwards; fixes land |
| upstream git checkout | node-e | no `fork` remote; role 51 is a no-op |
| non-git pip-vendored venv | node-b | no source tree; role 51 is a no-op |

Until every node is a fork checkout, runtime fixes (e.g. the
`HERMES_DELEGATED_CHILD_CONTEXT` snapshot exclusion) reach only the primary.

## Behaviour

1. Missing `.git` → `git init` in place, add the `fork` remote, `git fetch`,
   `git checkout -f -B main fork/main`. The existing `venv/` is untracked and
   preserved.
2. Existing checkout → ensure the `fork` remote, fetch.
3. Converge: fast-forward when `fork/main` is a descendant; otherwise quarantine
   (`head`, `status`, `local.patch` under `~/.hermes/quarantine/`) and
   `git reset --hard fork/main`.
4. If the runtime moved or the runtime is not installed editable → re-run
   `venv/bin/pip install -e . --no-deps`.
5. Restart `hermes-gateway.service` (user scope) when the runtime moved.

Idempotent; the venv is never destroyed.

## Exclusions

A node on a newer upstream line can be opted out with
`runtime_uniform_exclude: true` (see `host_vars/node-e.yml`). node-e runs
Hermes v0.21.5 whose managed interpreter lacks the fork's dependencies; forcing
it to the fork runtime crash-loops the gateway until that env is reconciled.

## Verify

```bash
~/.hermes/hermes-agent/venv/bin/hermes --version
git -C ~/.hermes/hermes-agent remote get-url fork
git -C ~/.hermes/hermes-agent rev-parse HEAD   # == fork/main
```
