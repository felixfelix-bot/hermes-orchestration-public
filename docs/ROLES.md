# ROLES — the Ansible role set

> Cross-ref: [../DECISIONS.md](../DECISIONS.md), [ARCHITECTURE.md](ARCHITECTURE.md),
> [DISPATCHER.md](DISPATCHER.md), [REPORTING.md](REPORTING.md). Mirrors
> `~/openrouter-automation` conventions — see `~/tooling-docs/ansible-patterns.md`.

Roles are `NN-name/` dirs with only `tasks/main.yml` (+ optional `files/`),
imported one-per-task from `playbook.yml` in numeric order.

| Role | Purpose | Key decisions |
|---|---|---|
| `00-bootstrap` | worker-base profile; `worker_model`/`worker_harness` vars; worktree + home isolation; AGENTS.md template; **llms.txt** generation; **Zread** MCP wiring (opencode global + Hermes); **Pi** + **grill-me** + **tooling** skills; tooling-docs symlink | D-011/012, D-030, D-031, D-035, D-036 |
| `10-monitors` | `zai-watch` (z.ai quota) + `disk-watch` (disk) — watchdog cron scripts + gateway | D-015 |
| `20-kanban-boards` | 1 kanban board per repo (27) | D-001 |
| `21-worktree-sync` | reconciler: profiles follow `git worktree list`; skip `/tmp`; migrate relatr; auto-assign `worker_harness` from repo language | D-002/003/004/010, D-037 |
| `22-priority-gc` | classify states (pending/active/parked/archived); read/write `priorities.yaml`; onboarding nudges; merge-gc | D-005..009, D-013/014 |
| `30-throttled-daemon` | dispatch loop: throttle gate, rank by hybrid priority, cap=3, usage logging; systemd user timer | D-015/016/017/018 |
| `40-signal-escalation` | JMP→Signal (signal-cli) + Nostr-DM fallback; funding Cashu→Boltz | D-019 🔴 blocked |
| `50-spawn-worker` | `git worktree add` → reconcile; per-task harness + model selection | D-002 |
| `60-reports` | daily summary (Signal) + weekly progress (Nostr NIP-23, dedicated npub, redacted) | D-020..023 🔴 partial (npub) |
| `70-retrospective` | Fri/Mon busy-rule; Signal diff→approve→apply; all knobs in scope | D-024..026 🔴 blocked (Signal) |
| `80-synergy-prana` | repo mapping via llms.txt + Zread; overlap/external-watch alerts; NIP-34 issue creation (PRana, propose→approve) | D-031..034 |
| `62-disk-survey` | read-only fleet disk overview + low-hanging-fruit finder (`scripts/fleet/disk_survey.py`); `playbook-disk-survey.yml` targets any node via `--limit`; output → `~/.hermes/bot/disk_survey.json` | D-128 §14 |

## Status legend
✅ built & live · 🟡 code ready / partial · ⬜ ready to build · 🔴 blocked on external input

## Implementation order
`00` → `10` → `20` → `21` → `22` → `30` → `50` → `80` are unblocked and safe
(profiles start `pending` → **zero token spend** until the user sets priorities).
`40`/`60`/`70` are blocked on Signal registration, agent-npub generation, and
KeePass (see [TODO.md](../TODO.md)).
