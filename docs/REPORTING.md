# REPORTING — daily, weekly, retrospective

> Cross-ref: [../DECISIONS.md](../DECISIONS.md) D-019..D-026. Implements roles
> `40-signal-escalation`, `60-reports`, `70-retrospective`. All times CET/CEST.

## Three artifacts (share one weekly digest)
| Report | Audience | Channel | Cadence | Content |
|---|---|---|---|---|
| Daily summary | operator (private) | Signal (Nostr-DM fallback) | daily | per-project: state, tokens today, quota headroom + **"Needs your input"** (pending priorities) |
| Weekly progress | **public** | Nostr NIP-23 longform | **Sun 20:00 CET** | per-project: commits, PRs merged, tasks done, worktrees created/archived, blockers — **auto-redacted** (no security/internal/$) |
| Weekly retrospective | operator (private) | **Signal chat (async)** | **Fri 14:00 CET or Mon 09:00** (busy-rule) | what worked/didn't + **proposed Hermes config diff** → operator approves → applied |

The progress report and retro derive from one weekly digest computed once; the retro uses the progress report as context.

## Escalation channel (D-019)
- **Primary: Signal** via JMP.chat number → `signal-cli` → Hermes native `signal` platform (`--deliver signal`).
- **Fallback: Nostr gift-wrap DM** (`nak gift-wrap` → operator `npub1fleet…`) — reuse `~/openrouter-automation` `send-notification.sh`.
- Funding: Cashu → Boltz → on-chain BTC → JMP. See `~/tooling-docs/cashu-boltz-funding.md`.

## Publishing identity (D-020, BLOCKED)
- **Dedicated agent npub** (not operator's). Generated via `~/openrouter-automation` role `02-nostr-identity`; nsec in KeePass.
- All public longform signed with it.

## Retrospective apply flow (D-024)
1. Analyze `usage.csv` + throttle events + dispatch outcomes + state transitions.
2. Compose config-diff proposal (concurrency, dormancy thresholds, `priorities.yaml`, `worker_model`, throttle thresholds — all in scope).
3. Send diff over Signal; **operator approves** (propose→approve→apply).
4. On approval: daemon applies safe vars (`priorities.yaml`, `worker_model`); flags config.yaml knobs for approved edit / ansible re-run.

## Catch-up
All three are systemd user timers, `Persistent=true`, `last_run/<job>.ts` at-most-once guard. Long offline → latest-only summary, no multi-period backfill.
