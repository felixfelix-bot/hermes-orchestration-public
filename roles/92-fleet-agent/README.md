# 92-fleet-agent

Publishes a node's **own live state** to its **own relay**, over the private FIPS
mesh, with no third-party hop. Part of the fleet nostr control plane
(`plans/PLAN-fleet-nostr-control-plane.md`, phase **P2**).

```
d = fleet/status/<node>      kind 30078   full telemetry   (the dashboard card)
d = fleet/heartbeat/<node>   kind 30078   liveness + status_age_s
```

Both are **addressable / replaceable** (NIP-33): a re-publish overwrites, so
there is exactly ONE status event and ONE heartbeat per node, forever.

## Why two events

| | answers | published when |
|---|---|---|
| **status** | "what is the node doing?" | the collector produced fresh output |
| **heartbeat** | "is the node *there*?" | every tick, always |

The plan's requirement is that a **stale node must be visibly stale, not
silently absent**. A single event cannot express both: if the node dies, its one
event simply gets old (fine), but if only the *collector* dies the node would
look fresh forever. So the status event carries `status_age_s` (how old the
underlying `fleet_health.json` is at publish time) and the heartbeat carries
`stale: true` whenever the collector is missing or behind
(`fleet_agent_stale_after_s`, default 300 s). A broken collector therefore shows
up as a live node with a stalled status — which is the truth.

## What it collects — and what it does NOT

The agent **collects nothing itself**. It reads
`~/.hermes/bot/fleet_health.json`, produced by the canonical collector
`scripts/fleet/fleet_health.py` (the same file the bleed guard, arbiter and
`fleet_status` MCP already consume). `ExecStartPre` refreshes it each tick.

The P2 **spec amendment (manager, 2026-10-13)** added the operator's two missing
signals to that canonical collector — not to a parallel one:

- **swap THRASH** — `pswpin`/`pswpout` **rates** (MiB/s) from `/proc/vmstat`,
  plus a `thrashing` boolean and severity. `swap_used_mb` is a *volume*: a node
  with 2 GB parked and `si/so == 0` is **not** thrashing (that exact confusion
  nearly ruled node-e out of the P1 converge on 2026-10-13).
- **metered internet drain** — bytes across the `bandwidth.json`
  `metered_interfaces`, joined to the cycle budget → `gb_used`,
  `pct_of_budget`, `cycle_resets_at`, and the top draining service. A node with
  **no** metered interfaces (a VPS: `node-c`, `node-d`) is labelled
  `scope: unmetered`, never `gb_used: 0` — "zero drain" and "not applicable" are
  different answers.

Both live on `fleet_health.json` under `swap_thrash` and `bandwidth`, so the
peer copy (`peers/<node>.health.json`) and the relay event carry them too.

## Netns — read this before "fixing" the isolation

The upstream `jmcorgan/fips` `examples/sidecar-nostr-relay` runs its own FIPS
daemon in a **private netns**. This role does **not**, and neither does
`91-fleet-relay` (**Option A**, manager decision 2026-10-13): on a fleet node
those FIPS ports are already the node's own mesh daemon, and a second npub is in
no peer's roster. The relay — and therefore this agent — rides the node's
**existing** mesh and the node's **existing** fleet key.

Consequence: "run INSIDE the FIPS netns (same namespace as the relay)" holds
trivially — there is exactly one namespace on the node, and the agent is a
native systemd **user** unit in it. There is no container and no second netns to
enter. Adding one would break reachability, not improve isolation.

## Identity

- signing key: the node's fleet identity, `~/.hermes/keys/hermes-ops/<node>.nsec`
  (the same key role 91 publishes its kind 10002 outbox with). It stays on the
  node; the role never templates it and never logs it.
- relay address: **the node's own raw `fips0` address** →
  `ws://[fd59:…]:80`, discovered at converge time and pinned into the unit as
  `Environment=FLEET_RELAY_URL`. NOT `ws://<npub>.fips:80` — see below.

## Defects found by EXECUTING it (node-e, 2026-10-13)

The role passed `--syntax-check`, its contract tests and `--check` while
carrying three defects that only a real converge could reveal. All three are now
pinned by regression tests; two of them made the operator's headline signals
silently useless.

1. **A node cannot resolve its OWN `<npub>.fips` name.** On node-e the lookup dies
   with `lookup npub1xd…fips on 127.0.0.53:53: server misbehaving` and `nak`
   exits 3 — while the SAME name resolves fine from a peer, which is exactly why
   P1's peer readback passed and this only surfaced when the relay was addressed
   from the node itself. The self-target is the raw `fips0` address (the same
   thing role 91 publishes against). The npub name remains valid **for peers**.
2. **An empty-PIPE stdin publishes nothing, silently.** `subprocess.run(...,
   input="")` — and `printf '' | nak event …` — makes `nak` v0.21.2 exit **0**
   with empty stdout+stderr while storing nothing. Only a real `/dev/null`
   stdin works, so `publish()` uses `stdin=subprocess.DEVNULL` AND requires an
   explicit `success`/`published` token before reporting `ok`, so `rc=0, out=""`
   fails closed. Liveness is the agent's only hard failure — it must not be
   satisfied by a no-op.
3. **The swap RATE flickered valid/invalid.** `fleet_health.py` runs from both
   `fleet-health.timer` AND this role's `ExecStartPre`, on 120 s schedules
   **offset by ~16 s**. Comparing against merely the *previous* sample meant one
   of the two always measured a sub-`SWAP_MIN_WINDOW_S` (20 s) delta and
   reported `rate_valid: false` — the operator's thrash signal would *look*
   present while saying nothing on alternating ticks. `_signals()` now keeps a
   short sample ring (`SIGNAL_HISTORY_MAX`) and computes the rate against the
   newest sample whose age is a **usable** window (`pick_baseline`). Verified
   live: two collector runs 2 s apart still report `window_s=27.0`,
   `rate_valid=true`. The old flat sample file is still read (migrated in
   place), so no node loses its baseline on upgrade.

Also: the timer's `systemd` start task is gated on `not ansible_check_mode` —
under `--check` the unit file has not been written yet, and the module fails
with *"Could not find the requested service"*, which would break deploy.sh's
mandatory `--check` pre-flight.

## Requirements

- `03-fips-mesh` — `fips0` carries a global IPv6 address,
- `91-fleet-relay` — the relay (the mesh edge + the pinned `nak`),
- the login user owns the fleet key and runs a user systemd instance
  (lingering), as the fleet-health timer already does.

## Converge (one node)

```bash
scripts/fleet/converge_request.sh playbook-fleet-agent.yml --limit node-e
# or, once merged:  scripts/deploy.sh playbook-fleet-agent.yml --limit node-e
```

## Verify (gate 6 — read back FROM THE RELAY, never PLAY RECAP)

From a **peer** in the mesh:

```bash
nak req -k 30078 -t d=fleet/status/<node> ws://<node-npub>.fips:80
# fresh `created_at`; kill the publisher and the NEXT read grows `age_s`
nak req -k 30078 -t d=fleet/heartbeat/<node> ws://<node-npub>.fips:80
```

From the node itself the raw address must be used, because the node cannot
resolve its own name (finding 1 above):

```bash
nak req -k 30078 -t d=fleet/status/<node> "ws://[$(ip -6 -o addr show dev fips0 scope global | awk '{print $4}' | cut -d/ -f1)]:80"
```

On the node itself:

```bash
systemctl --user is-active fleet-agent.timer
systemctl --user list-timers fleet-agent.timer
~/.hermes/scripts/fleet_agent.py --dry-run   # build the events, publish nothing
```

## Rollout

P2 converges **one** node (`--limit`). P7 fans the same playbook out to the rest
of the fleet; each node publishes under its own existing mesh identity, so no
peer roster change is needed and no node's events collide with another's.
