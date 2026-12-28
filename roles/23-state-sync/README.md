# 23-state-sync

Restores **versioned repo state → live Hermes locations** so a machine can be
rebuilt from `git clone + ansible-playbook`. It is the inverse of
`scripts/sync/state_sync.py` (D-120 Task 1), which syncs live → repo.

## What it does

| Repo source | Live destination |
|---|---|
| `scripts/engine/*.{py,sh}` | `~/.hermes/bot/` |
| `scripts/operator/*` | `~/scripts/` |
| `scripts/sync/state_sync.py` | `~/.hermes/bot/` |
| `state/manager/**` (SOUL.md, profile.yaml, memories/, cron/jobs.json) | `~/.hermes/profiles/manager/` |
| `state/worker-base/**` (SOUL.md, profile.yaml) | `~/.hermes/profiles/worker-base/` |
| `systemd/*.{service,timer}` | `~/.config/systemd/user/` |
| `state/crontab.txt` | user crontab (via `cron` module) |

…then `systemctl --user daemon-reload` (only if a unit changed).

## Design properties

- **Copy, not symlink** — worktrees get deleted; canonical copies survive.
- **Idempotent** — `copy` reconciles by checksum, `cron` dedups by name. Running
  twice yields zero changes.
- **Source-guarded** — inputs are discovered with `find`/`stat`. Any source not
  yet in the repo (e.g. `state_sync.py`, `state/` trees) is a clean no-op, so
  the role is safe to run **before** D-120 Tasks 1/6 populate the repo.
- **Secret-safe** — trusts `state/` is already sanitized upstream by
  `state_sync.py`. Never touches `.env`, `auth.json`, or `*.db`.

## Variables

| Var | Default | Purpose |
|---|---|---|
| `repo_dir` | `{{ playbook_dir }}` | repo root (set in `playbook.yml`) |
| `hermes_home` | `~/.hermes` | (set in `playbook.yml`) |
| `bot_dir` | `~/.hermes/bot` | (set in `playbook.yml`) |
| `state_sync_manage_crontab` | `true` | set `false` to skip crontab management (tests/sandboxes) |

## Testing

```
# full idempotency proof in an isolated sandbox (throwaway HOME, no side effects)
bash tests/run_idempotency_check.sh

# run only this role on the real machine
ansible-playbook playbook.yml --tags state-sync
```
