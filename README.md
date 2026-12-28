# hermes-orchestration

A Hermes Agent multi-agent orchestration layer: one kanban board per repo, one
worker profile per git worktree, a priority-aware throttled dispatcher, and
Signal/Nostr reporting + a weekly config-tuning retrospective.

> **Sibling of** [`~/openrouter-automation`](../openrouter-automation) — reuses
> its Cashu wallet, Nostr identity tooling, and z.ai subscription automation.
> See [docs/CROSS-REFS.md](docs/CROSS-REFS.md).

## Quick navigation (load only what you need)

| If you need… | Read this |
|---|---|
| The big picture / entity model | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Every locked decision + rationale | [DECISIONS.md](DECISIONS.md) |
| What's done vs. pending (checklists) | [TODO.md](TODO.md) |
| How dispatch/throttle/priority/dormancy work | [docs/DISPATCHER.md](docs/DISPATCHER.md) |
| Daily/weekly/retro reports + Nostr publishing | [docs/REPORTING.md](docs/REPORTING.md) |
| The 10 Ansible roles + what each does | [docs/ROLES.md](docs/ROLES.md) |
| State sync: what gets versioned, secrets, bootstrap | [docs/STATE-SYNC.md](docs/STATE-SYNC.md) |
| Dependencies on openrouter-automation & opencode | [docs/CROSS-REFS.md](docs/CROSS-REFS.md) |

## One-paragraph design
`git worktree list` is the **source of truth**. The reconciler
([`21-worktree-sync`](docs/ROLES.md)) creates one Hermes worker **profile** per
worktree (~46) and one kanban **board** per repo (27). Each profile is in one of
4 states — `pending` (new, never auto-prioritized), `active`, `parked` (dormant
or stale, kept not deleted), `archived` (merged to main/master). The
[`30-throttled-daemon`](docs/DISPATCHER.md) dispatches only `active` profiles,
ranked by hybrid priority (`priorities.yaml` + activity), gated by the z.ai
rate-limit monitor, capped at concurrency 3, logging usage. Reports + retro flow
out over Signal (private) and a dedicated agent npub (public Nostr longform).

## Status
Bootstrap + monitors built and live. Boards/profiles/reconciler/dispatcher
implemented in this repo. Signal escalation + Nostr publishing **blocked** on
JMP/Signal registration and agent-npub generation — see [TODO.md](TODO.md).

## Run
```bash
make ansible        # apply all roles (idempotent) — see Makefile
```
All scheduled jobs are systemd **user** timers with `Persistent=true` +
`loginctl enable-linger` (gateway already running), so missed runs catch up on boot.

## State Management
This repo is the **source of truth** for all reproducible Hermes state — bot
scripts, operator scripts, profile config, skills, memories, cron jobs, and
reports. The `state_sync.py` tool copies live state into the repo (committed),
strips secrets, and can restore it onto a fresh machine. Full architecture,
secrets policy, and troubleshooting: **[docs/STATE-SYNC.md](docs/STATE-SYNC.md)**.

```bash
make state-sync          # pull live state into the repo + commit  (state_sync.py)
make state-sync-dry-run  # preview what would change               (--dry-run)
make state-sync-diff     # show diff since last sync               (--diff)
make bootstrap           # set up a new machine end-to-end          (--restore + ansible)
```

> `make sync` (without the `state-` prefix) is the **worktree reconciler**
> (`worktree_sync.py`), not the state sync tool — see
> [docs/STATE-SYNC.md §3.2](docs/STATE-SYNC.md) for the naming note.

**New machine quick start:**
```bash
git clone <hermes-orchestration-url> ~/hermes-orchestration
cd ~/hermes-orchestration
make bootstrap           # restores state, applies ansible, prompts for .env secrets
```
Secrets (`.env`, `auth.json`, `*.db`, `sessions/`, `cache/`) are **never** synced
— see [secrets handling policy](docs/STATE-SYNC.md#4-secrets-handling-policy).

## Infrastructure

Host + service inventory for the OrangeSync/Tollgate VPS estate: [`docs/INFRASTRUCTURE.md`](docs/INFRASTRUCTURE.md) (agent skill: `devops/tollgate-infrastructure`).

## Network topology (Hermes site)

Live physical arrangement (observed 2026-12-20). Active paths are `===`; inactive /
unconfigured ones are marked `(down)`.

```text
Internet / upstreams
  EnterSSID 192.0.2.2.1        StarGate (Wi-Fi STA, phy1-sta0 -> wwan5)      NR7101 (lan3 -> wan3)
  (ACTIVE, lan5/wan4)          (DOWN: wwan5/phy1-sta0 not up)                (DOWN: no carrier lan3)
        │                                 │                                          │
        └─────────────────────────────────┼──────────────────────────────────────────┘
                                          ▼
                         GL-MT6000 "OpenMPTCProuter"
                           - lan5  / wan4  (192.0.2.2.6)   multipath on, backup false  ACTIVE
                           - phy1-sta0 / wwan5             multipath on, backup false  (down)
                           - lan3  / wan3  (NR7101 cellular) multipath on, backup true  (down)
                           - phy0-sta0 / wwan24 (optional sta24)                         (down)
                           - mqvpn tunnel: tun0 10.255.220.11 <-> 10.255.220.1 (bond-server)
                           - br-private 192.0.2.50.1 = hermes-lan (Wi-Fi AP hermes-lan + eth1)
                                          │
                    hermes-lan switch + hermes-lan Wi-Fi AP
        ┌─────────────────────────────────┼────────────────────────────────────────────────┐
        │                                 │                                                │
  tollgate-9BD4 (GL-MT3000)         tollgate-WE84 (COMFAST CF-WR632AX)              other hermes-lan hosts
    eth0 192.0.2.50.205 (WAN)         wan: no IP / no default (down)                   (t14, node-a, node-b, ...)
    eth1 192.0.2.98.1 (LAN)           br-lan 192.0.2.63.1
    phy0-sta0 -> TollGate-MT6000            │
        │                                    │
  node-f enx6c6e0750c33b               node-f enx9c69d3ca3cfe
    192.0.2.98.201                    192.0.2.63.244

  Bond-server path (parallel branch from the MT6000 WANs, through the public internet):
  MT6000 WAN legs ──► EnterSSID / StarGate / NR7101 ──► public internet
      ──► 167.235.218.44 (mptcp-hel1 / bond-server: mqvpn0 10.255.220.1,
          MPTCP endpoint 167.235.218.44 id 1 dev eth0, omr-bonding 10.255.248.1)
      ──► Internet
```

How bonding works: each **active** MT6000 upstream (EnterSSID `lan5`/`wan4`,
StarGate `phy1-sta0`/`wwan5`, NR7101 `lan3`/`wan3`, optional `wwan24`) creates an
MPTCP subflow to the same public **bond-server** (`mptcp-hel1`, `167.235.218.44`)
inside the OMR/mqvpn tunnel (`tun0 10.255.220.11` ↔ `mqvpn0 10.255.220.1`). The
bond-server terminates MPTCP and aggregates traffic across the subflows; traffic
then leaves the bond-server to the internet. Today only `wan4` (EnterSSID) is up,
so there is a single active subflow. The lab routers (`tollgate-9BD4`,
`tollgate-WE84`, `tollgate-AF92`, `GL-E750`) hang off `hermes-lan`, i.e. they are
**downstream** of the MT6000, not part of the WAN/bond path.

node-f has one Ethernet cable to the LAN port of each lab router (MT3000 LAN
`enx6c6e0750c33b` → `192.0.2.98.201`; WE84 LAN `enx9c69d3ca3cfe` → `192.0.2.63.244`)
and its `wlp59s0` is on EnterSSID (`192.0.2.2.12`). The extra adapters to the
MT3000 WAN side / other router LAN ports are currently down/no carrier.

The same topology is on the Grafana `MT6000 Multi-WAN Bond` dashboard
(`https://bond.orangesync.tech/d/mt6000-bond`) with active paths highlighted and
inactive ones greyed out. It is fed by `scripts/fleet/topology_exporter.py`,
installed on the `[bond_exporters]` host by `playbook-topology-exporter.yml`
(role `97-topology-exporter`, FIPS `:9105`); the dashboard Canvas is built by
`tollgate-ingress/scripts/build_topology_panel.py`.

## GL-MT3000 TollGate MPTCP gateway (2026-12-25)

`tollgate-76AA` (GL-MT3000, `192.0.2.97.1`) is the Hermes switch/wired-LAN
gateway running the generic `tollgate-module-basic-go` MPTCP bond (pinned
artifact + schema config), not OMR firmware:

- **LAN**: `br-private` = `192.0.2.97.0/24` (wired switch port `eth1`, private
  management AP visible); `br-lan` = `192.0.2.1.0/24` (captive-portal guest APs
  on 2.4 + 5 GHz, NDS gateway interface `br-lan`).
- **Uplinks**: `phy0-sta0` = FRITZ!Box 2.4 GHz (`192.0.2.178.0/24`, gateway
  `192.0.2.178.1`, metric 10) and `eth0` = StarGate wired (`10.2.0.0/16`,
  gateway `10.2.0.1`, metric 20). StarGate 2.4 GHz was too weak (-81 dBm) at the
  device, so the bands were swapped; the two uplinks have distinct public
  egress addresses.
- **Bond**: `167.235.218.44:65101`, `policy: guest_only`,
  `transport: proxy-terminated`, `key_format: base64-key`, uplinks
  `[phy0-sta0, eth0]`, steering `steering_cidr: 192.0.2.1.0/24` (NDS-marked)
  plus `trusted_steering_cidrs: [192.0.2.97.0/24]` (managed LAN via the bond's
  built-in Shadowsocks-over-MPTCP proxy).
- **Stealth**: `stealth_mode` schema boolean hides the guest APs only; private
  management AP stays visible. Toggle via `ansible-playbook
  playbook-tollgate-gateway.yml -e tollgate_gateway_stealth_mode=true|false`,
  `tollgate config set stealth_mode true|false`, or the admin Settings page.
- **Automation**: role `91-tollgate-gateway` + `group_vars/tollgate_gateway.yml`
  + `scripts/fleet/tollgate_gateway_apply.py`; pinned artifact commit/sha in the
  group vars, credentials read from trust-root OpenBao
  (`secret/fleet/omr-server`, `secret/fleet/tollgate-76aa-uplinks`) at apply
  time and never stored in the repo. The role verifies endpoints, limits,
  steering chain, SOCKS/TPROXY listeners, stealth flags and bond SOCKS egress.
- **Opt-in mining / ehash (Phase 6)**: disabled by default in the role
  (`tollgate_gateway_mining_manage: false`) because pinned `f1a68d17` predates
  the `mining` schema block. A mining-capable artifact was piloted separately
  (temporary stacked `#1333 + #1334` artifact `c492c7fb`, since rolled back to
  `f1a68d17`): valid guest-AP share -> local credit -> 60 s NDS gate ->
  `Authenticated`, with `allow tcp port 3333` added/removed cleanly. To enable
  later, pin a mining-capable artifact, set `tollgate_gateway_mining_manage:
  true`, and name the OpenBao secret for `pool_password` (values never in this
  repo); see `roles/91-tollgate-gateway/README.md`.

## MT6000 / OMR hardware note

OMR remaps the GL-MT6000 ports: the four 1G case-labeled **LAN** ports are `lan1`–`lan4` / **WAN1–WAN4**, and the 2.5G `eth1` port is the OMR **LAN** at `192.0.2.50.1/24`. See [docs/MT6000-OMR-PORT-MAPPING.md](docs/MT6000-OMR-PORT-MAPPING.md).
