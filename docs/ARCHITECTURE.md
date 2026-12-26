# ARCHITECTURE

> Audience: anyone implementing or reviewing the system. Cross-ref:
> [../DECISIONS.md](../DECISIONS.md), [DISPATCHER.md](DISPATCHER.md),
> [ROLES.md](ROLES.md).

## Entity model
```
                         ┌─────────────────────────────────────────┐
   you ──Signal──►       │  Orchestrator (default profile)          │
   (JMP number)          │  model: glm-5.2 · 30-throttled-daemon     │
   ◄── Nostr-DM fallback │  reads zai_state.json + priorities.yaml   │
                         └────────────────────┬────────────────────┘
                                              │ dispatch (per board, ranked, capped=3)
        ┌───────────────┬────────────────────┼──────────────┬────────────────┐
        ▼               ▼                    ▼              ▼                ▼
   board:market   board:tollgate-mod   board:balloon   board:openrouter   …(27)
   ┌────────────┐ ┌─────────────────┐ ┌──────────────┐ ┌───────────────┐
   │ profile:   │ │ profile:        │ │ profile:     │ │ profile:      │   ← one profile
   │  market-   │ │  tollgate-...-  │ │  balloon-... │ │  openrouter   │     per worktree
   │  nip53-    │ │  set-hostname   │ │  meshcore-pr │ │               │     (~46 total)
   │  rebase    │ │  …(8)           │ │  …(3)        │ │               │
   └─────┬──────┘ └────────┬────────┘ └──────┬───────┘ └───────┬───────┘
         └──────────────────┴────────────────┴─────────────────┘
                              opencode worker (opencode skill, workdir=pinned)
```

| Entity | Granularity | Count | Lifetime | Source of truth |
|---|---|---|---|---|
| Kanban **board** | per repo | 27 | durable | `hermes kanban boards` |
| Worker **profile** | per git worktree | ~46 | ephemeral | `git worktree list` |
| **Worktree** | per branch | ~46 | ephemeral | `git worktree list` |

## Profile state machine
```
                 (new worktree, no priorities.yaml entry)
                            │
                            ▼
                         pending  ──never auto-default; nudged daily──┐
                            │ (user replies with priority)            │
                            ▼                                         │
   ┌───────────────────── active  ◄──────────────┐                    │
   │  (dispatched, throttle+cap permitting)       │ (user un-parks /   │
   │                                              │  activity resumes) │
   ▼ (14d idle OR >50 behind OR user-parks)       │                    │
   parked ────────────────────────────────────────┘                    │
   │  (kept, NOT deleted; 0 tokens)                                     │
   │                                                                    │
   ▼ (branch in `git branch --merged <default>`)                        │
   archived  (profile archived, tasks complete; worktree removed only   │
             if merged AND `git status --porcelain` clean)              │
                                                                        │
   ── escalations/reports → you via Signal (Nostr-DM fallback) ◄────────┘
```

## Data files (`~/.hermes/bot/`)
| File | Purpose | Owner |
|---|---|---|
| `priorities.yaml` | repo → {priority, pinned, parked}; profile overrides | user + daemon |
| `zai_state.json` | live z.ai quota + `throttle` flag | `10-monitors/zai-watch` |
| `usage.csv` | per-tick per-profile token/cost log | `30-throttled-daemon` |
| `last_run/<job>.ts` | at-most-once guard for periodic jobs | `60-reports`/`70-retrospective` |
| `npubs.env` | Nostr npub watchlist (responsibility #8) | user |

## Key invariants
1. `git worktree list` ↔ profile set are reconciled every tick (D-003).
2. No profile under `/tmp` is ever created (D-010).
3. `pending` profiles never dispatch (D-006) — so adding the system burns zero tokens until you prioritize.
4. Nothing is deleted unless merged + clean (D-008).
