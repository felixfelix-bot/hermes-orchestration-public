# 86-tbmg-runner

The self-hosted GitHub Actions runner that drives the **TBMG Trust Pipeline**
(build the tollgate module -> OpenWrt VM lab -> physical bench).

## Why
The runner must build OpenWrt artifacts and reach the physical bench. It lives on
the unmetered build VPS (`node-c`) so CI never spends metered LAN data, and
reaches the ELECTED router-bench gateway (`node-a`) over the private **fips**
mesh (ADR-018) — not public SSH.

## What it does
1. Generates a **dedicated, per-machine** SSH keypair (`~/.ssh/id_tbmg_gateway`)
   and installs a `Host node-a` alias that uses it over fips. Least privilege:
   the CI host never reuses the fleet mesh identity (`id_fleet`).
2. Registers a repo-scoped self-hosted runner for
   `OpenTollGate/tollgate-module-basic-go`, labelled `tbmg,tbmg-build,linux-x64`.
   The short-lived registration token is minted from the controller's `gh` auth;
   no long-lived PAT is stored.
3. Installs the runner as a systemd service and adds the runner user to `docker`.

## Run
```sh
scripts/deploy.sh playbook-tbmg-runner.yml
```
The second play authorizes the runner's dedicated public key on the gateway
(`[router_bench]`).

## Scaling
Add a host to `[tbmg_runners]` and re-run; the role is idempotent and
data-driven.
