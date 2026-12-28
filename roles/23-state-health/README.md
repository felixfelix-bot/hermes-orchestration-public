# 23-state-health

Hermes **component health + autonomous repair** (Phase S / ADR-019, formerly
role `11-fleet-health`) **plus fleet `state.db` health, snapshots and
loss-aware auto-repair**.

## Component health (six + one)
`gateway`, `workers`, `kanban_sync`, `responder`, `fips`, `timers`, and now
`state_db` — probed by `scripts/fleet/fleet_component_health.py`, which merges a
`components{}` block into `~/.hermes/bot/fleet_health.json`.

## Repair loop
`scripts/fleet/fleet_component_guard.py` reads the component status and, after
`STRIKES` bad ticks, invokes the mapped verb in `scripts/fleet/fleet_remediate.py`:

| component | verb |
|---|---|
| gateway | `restart-gateway` (idle-gated) |
| workers | `reap-stale` |
| kanban_sync | `resync-kanban` |
| responder | `re-elect-responder` |
| fips | `restart-fips` |
| timers | alert-only (`notify`) |
| state_db | `repair-state-db` (loss-aware) |

Installed as `fleet-component-guard.timer` (2 min, `--apply`).

## state.db health (2026-09-28)
- **Probe** — `scripts/fleet/state_db_health.py` runs a snapshot-based
  `quick_check` per profile (SQLite backup API; never pokes a live DB). Small
  DBs are checked live; ≥ `SNAPSHOT_THRESHOLD_BYTES` (or on timeout) via a
  snapshot with a hang guard. Emits a machine-readable result and merges
  `state_db` into the component block.
- **Snapshot** — `scripts/fleet/state_db_snapshot.py` writes a 15-minute rolling
  snapshot (keep 24 h) plus a daily snapshot (keep 14 d) per profile, staggered.
- **Auto-repair** — `scripts/fleet/state_db_autorepair.py` is the codified form
  of the manual 2026-09-28 recovery: idle-gate + stop gateway → preserve
  `state.db*` + malformed backups → `hermes sessions recover --allow-partial`
  across every candidate copy → pick the best (prefer `loss_detected=false`) →
  validate (`integrity_check`, `quick_check`, counts) → install + `VACUUM` →
  restart → `hermes -z` verify. On any failure the original DB is restored; the
  node is never left down.
  - **Policy**: auto-apply only when the recovery is `loss_detected=false`;
    otherwise alert and keep artifacts. See
    `state/fleet/state_db_guard.json` for the kill-switch, budget, cooldown,
    thresholds and retention.

## Safety
- **kill-switch**: `~/.hermes/bot/.component_repair_off` (components) and
  `~/.hermes/bot/.state_db_repair_off` (state.db) disable all actions
- **budget / cooldown / strikes** per `component_repair.json` and
  `state_db_guard.json`
- never acts on a quarantined node; every action is ledgered to
  `fleet_interventions.jsonl` + alerts the operator

## Cross-node
`fleet_remediate.peer_ssh()` lets a healthy peer run the same verbs on a broken
node. For state.db the default is **detect + page**; auto-repair across nodes is
reserved for the `fleet_deadman` dead-watchdog path (`state_db_peer_autorepair`).
