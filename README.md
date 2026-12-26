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
