# DISPATCHER — throttled, priority-aware daemon

> Cross-ref: [ARCHITECTURE.md](ARCHITECTURE.md), [../DECISIONS.md](../DECISIONS.md) D-015/016/017/018, D-026.
> Implements roles `30-throttled-daemon`, `22-priority-gc`.

## Tick (every 60s, systemd user timer, `Persistent=true`)
```
1. read ~/.hermes/bot/zai_state.json
      └─ throttle == true  ──► LOG "throttled, skip", exit (0 tokens)
2. reconcile profiles to `git worktree list` (skip /tmp); NEW → onboarding flow
3. classify each profile:
     archived  if branch in `git -C <repo> branch --merged <default>`
     parked    if user-parked OR dormant(>14d) OR stale(>50 behind) OR pending(no priorities entry)
     active    otherwise
4. rank active by (user_priority asc, activity_score desc)
5. dispatch up to max_concurrent_children (3); write usage row per profile
6. daily/weekly: hand off to 60-reports / 70-retrospective
```

## Priority (`priorities.yaml`, hybrid)
```yaml
repos:
  market: { priority: 1, pinned: true }     # 1=highest
  fips:   { priority: 4, parked: true }     # skipped, kept
profiles: { <slug>: { priority: 2 } }        # optional per-worktree override
```
- **user_priority**: from this file (operator-maintained).
- **activity_score** (auto-derived): last opencode session (`opencode.db session.time_updated WHERE directory=<worktree>`), last commit (`git log -1 --format=%ct <branch>`), open kanban task count.
- Dispatch order: `user_priority asc, activity_score desc`.

## Onboarding (D-006/D-014)
New repo/profile not in `priorities.yaml` → state **`pending`** → **never dispatches**. Nudge: immediate + daily "Needs your input" (via `60-reports`). Reply writes the entry → flips to active.

## Busy-Friday rule (D-026, TUNING)
Retro preferred Friday 14:00 CET; defer to Monday 09:00 CET if **busy** = any of:
active dispatched profiles ≥ 2 · OR · tokens last 6h ≥ 50% daily budget · OR · z.ai throttle in last 24h · OR · un-approved config diff pending.

## Usage logging (`~/.hermes/bot/usage.csv`)
`ts,repo,profile,branch,tokens_in,tokens_out,cost,zai_session_pct,outcome`. Sources: kanban `runs`/`stats` + opencode.db per-session token fields + `zai_state.json`. Feeds the retrospective's concurrency tuning.

## Catch-up (D-017/018)
`Persistent=true` + per-job `last_run/<job>.ts` at-most-once guard. Long offline → one "since-last-run" summary, never multi-period backfill.
