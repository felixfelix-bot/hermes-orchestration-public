# State Sync — Architecture & Operations

> Decision: [D-120](../DECISIONS.md) · Plan: [PLAN-state-sync-architecture.md](PLAN-state-sync-architecture.md)
> Related: [ARCHITECTURE.md](ARCHITECTURE.md), [ROLES.md](ROLES.md), [../README.md](../README.md)

This repo (`hermes-orchestration`) is the **single source of truth** for every
reproducible piece of Hermes state — scripts, profile config, skills, memories,
cron jobs, reports. A fresh machine should be bootstrapped from
`git clone` + `./scripts/bootstrap_new_machine.sh` with **zero manual file
hunting**.

The `state_sync.py` tool copies live state **into** the repo (and commits it),
and can copy it **back out** onto a new machine (`--restore`). Secrets are never
synced; sanitised placeholders are committed instead.

---

## 1. Why we sync state

Roughly half of the manager's working state used to live only on disk — never in
git — so it could not be reproduced:

- **~17 bot-infrastructure scripts** in `~/.hermes/bot/` (model routing, proxies,
  budget tracking, key rotation, session/kanban tooling, …)
- **~9 operator scripts** in `~/scripts/` (worktree isolation, flake detection,
  A/B testing, quota checks, repo fixers, …)
- **Manager profile state** — `SOUL.md`, `profile.yaml`, skills, memories,
  cron-job definitions
- **Worker-base template** — `SOUL.md`, `profile.yaml`
- **Generated reports** in `~/reports/`
- **Systemd user units** and the **system crontab**

State sync closes that gap: the repo becomes the system of record, every change
is a git commit, and `git log` is the audit trail. See the [current-state
audit](PLAN-state-sync-architecture.md#current-state-audit) in the plan for the
full file inventory.

---

## 2. Directory structure

```
hermes-orchestration/
├── scripts/
│   ├── engine/              # bot infrastructure (synced from ~/.hermes/bot/)
│   ├── operator/            # operator scripts  (synced from ~/scripts/)
│   ├── monitors/            # monitoring scripts
│   └── sync/
│       └── state_sync.py    # THE sync tool
│
├── state/                   # versioned profile/runtime state (THE point of sync)
│   ├── manager/             # manager profile state
│   │   ├── SOUL.md
│   │   ├── profile.yaml
│   │   ├── config.sanitized.yaml   # secrets STRIPPED → {{SECRET:var}} placeholders
│   │   ├── cron/
│   │   │   └── jobs.json            # cron definitions (sanitised)
│   │   └── memories/
│   │       ├── MEMORY.md
│   │       ├── USER.md
│   │       └── projects.md
│   ├── worker-base/         # worker template state
│   │   ├── SOUL.md
│   │   └── profile.yaml
│   ├── manager-skills/      # manager-only skills (worker skills live elsewhere)
│   │   └── <skill>/SKILL.md
│   ├── reports/             # generated reports (weekly-summary-*.md, …)
│   ├── crontab.txt          # snapshot of the system crontab
│   └── systemd/             # hermes-*.service + zai-proxy*.service snapshots
│       └── zai-proxy.service.d/    # proxy env-gate drop-ins (*.conf)
│
├── roles/
│   └── 23-state-sync/       # ansible role: install scripts + restore state
│       └── tasks/main.yml
│
├── scripts/
│   └── bootstrap_new_machine.sh   # end-to-end bootstrap for a fresh host
│
└── docs/
    └── STATE-SYNC.md        # ← this file
```

**Mapping table — live path ↔ repo path**

| Live location | Repo destination |
|---|---|
| `~/.hermes/bot/*.py`, `*.sh` | `scripts/engine/` |
| `~/scripts/*` | `scripts/operator/` |
| `~/.hermes/profiles/manager/SOUL.md` | `state/manager/SOUL.md` |
| `~/.hermes/profiles/manager/profile.yaml` | `state/manager/profile.yaml` |
| `~/.hermes/profiles/manager/config.yaml` | `state/manager/config.sanitized.yaml` (sanitised) |
| `~/.hermes/profiles/manager/memories/` | `state/manager/memories/` |
| `~/.hermes/profiles/manager/cron/jobs.json` | `state/manager/cron/jobs.json` (sanitised) |
| `~/.hermes/profiles/worker-base/{SOUL.md,profile.yaml}` | `state/worker-base/` |
| `~/.hermes/profiles/manager/skills/<manager-only>` | `state/manager-skills/` |
| `~/reports/*.md` | `state/reports/` |
| `crontab -l` | `state/crontab.txt` |
| `~/.config/systemd/user/hermes-*.{service,timer}` | `state/systemd/` |

---

## 3. The sync tool — `scripts/sync/state_sync.py`

### 3.1 Modes

| Mode | Flag | Direction | Mutates repo? | Mutates live fs? |
|---|---|---|---|---|
| **Sync** (default) | — | live → repo | ✅ (git commit if changed) | ❌ |
| **Dry-run** | `--dry-run` | reports only | ❌ | ❌ |
| **Diff** | `--diff` | shows `git diff` since last sync | ❌ | ❌ |
| **Restore** | `--restore` | repo → live | ❌ | ✅ (bootstrap) |

### 3.2 Usage

```bash
# Default: copy live state into the repo and commit (no-op if nothing changed)
make state-sync
#   …equivalent to:
python3 scripts/sync/state_sync.py

# Preview what WOULD be copied — writes nothing
make state-sync-dry-run
#   python3 scripts/sync/state_sync.py --dry-run

# Show the diff since the last sync commit
make state-sync-diff
#   python3 scripts/sync/state_sync.py --diff

# Bootstrap a fresh machine from the repo's committed state
make bootstrap
#   ./scripts/bootstrap_new_machine.sh
#     ↳ runs state_sync.py --restore, then ansible-playbook playbook.yml
```

> **Naming note.** The Makefile `sync` target is reserved for the **worktree
> reconciler** (`worktree_sync.py`, role `21-worktree-sync`) — it maps Hermes
> profiles to `git worktree list`. State sync therefore uses the **`state-sync`**
> family of targets to avoid clobbering it. If you see `make sync` in older docs,
> it means worktree reconciliation, not this tool.

### 3.3 Commit message

```
state-sync: <ISO-8601 timestamp> — N files updated
```

If the tree is unchanged since the last sync, **no commit is created** (empty
commits are explicitly skipped — see §7 "too many commits").

---

## 4. Secrets handling policy

Secrets are the single most important safety property of this system. Three
layers defend against leakage:

1. **Exclusion list** (never read, never written) — enforced in the tool:
   `.env`, `.env.*`, `auth.json`, `*.db`, `*.db-shm`, `*.db-wal`,
   `sessions/`, `cache/`, `*.lock`, `*.pid`, `gateway.lock`, `gateway.pid`,
   `models_dev_cache.json`, `*.kdbx`, `*.key`.

2. **Sanitiser** — secrets-bearing files that *are* synced are scrubbed first:
   - `config.yaml` → `config.sanitized.yaml` — every API key / token / password
     value is replaced with a `{{SECRET:VAR_NAME}}` placeholder; lines matching
     `token=`, `key=`, `secret=`, `password=` are dropped.
   - `cron/jobs.json` — any `base_url` value containing an embedded key is
     stripped.

3. **`.gitignore` backstop** — even if the tool missed something, the patterns
   below stop it from being committed. The committed `.gitignore` mirrors the
   exclusion list:
   ```gitignore
   .env
   .env.*
   *.db
   *.db-shm
   *.db-wal
   auth.json
   sessions/
   cache/
   *.lock
   *.pid
   models_dev_cache.json
   *.kdbx
   *.key
   ```

### What is NEVER synced

| Path | Why |
|---|---|
| `~/.hermes/profiles/*/.env` | API keys, tokens |
| `~/.hermes/profiles/*/auth.json` | OAuth tokens |
| `state.db` (+ `-shm`/`-wal`) | runtime session DB, 90 MB+ |
| `kanban.db` | runtime kanban DB |
| `sessions/` | session transcripts (runtime) |
| `cache/` | LLM response cache |
| `*.lock`, `*.pid` | runtime lock/PID files |
| `models_dev_cache.json` | regenerable cache (2.4 MB) |

### Verify no secrets leaked

```bash
# Should print ZERO lines:
git ls-files | grep -E '\.env|auth\.json|\.db$|\.key$|\.kdbx$'

# Scan staged content for common key patterns (add to CI):
git grep -nE '(sk-[A-Za-z0-9]{20,}|api[_-]?key\s*=\s*["\x27][^"\x27]{8,})' \
  -- 'state/**' 'scripts/**' || echo "clean"
```

---

## 5. Bootstrap — setting up a new machine

The end-to-end flow for a fresh Ubuntu 22.04+ host:

```bash
git clone <hermes-orchestration-url> ~/hermes-orchestration
cd ~/hermes-orchestration
./scripts/bootstrap_new_machine.sh          # or: make bootstrap
```

`bootstrap_new_machine.sh` does, in order:

1. **Self-check** the repo is at `~/hermes-orchestration` (idempotent; safe to re-run).
2. **Restore state** — `python3 scripts/sync/state_sync.py --restore` copies
   committed `state/` files back to their live paths. It will **not** overwrite
   existing `.env` or `auth.json`; if those are missing it leaves them for step 4.
3. **Apply Ansible** — `ansible-playbook -i inventory.ini playbook.yml` installs
   scripts to live locations (symlinks where possible), the `23-state-sync` role
   wires up the sync tool itself, systemd units are installed, and
   `systemctl --user daemon-reload` is run.
4. **Prompt for secrets** — `.env` values are collected interactively (real
   values, never placeholders). Skipped silently if `.env` already exists.
5. **Install the cron/timer** — the state-sync timer (`*/30 * * * *`) is
   registered; first run confirms "up to date" (no spurious commit).
6. **Verify + summary** — prints what was installed, where, and any manual steps
   remaining.

> `--dry-run` mode validates every path without making changes — recommended on
> an unfamiliar host. The script is **idempotent**: a second run makes no
> changes if the first succeeded.

**Manual secrets checklist** (machine can't generate these):
- z.ai API key → `~/.hermes/profiles/manager/.env`
- Cashu wallet seed / mint URLs (if this host runs the treasurer)
- JMP.chat / Signal credentials (if this host does Signal escalation)
- Agent Nostr npub private key (if this host publishes reports)

---

## 6. The Ansible role — `roles/23-state-sync`

Installed as part of `playbook.yml` (numeric order keeps it after the reconciler
roles `20`–`22` and before the dispatcher `30`). Responsibilities:

1. Ensure `~/scripts/` and `~/.hermes/bot/` exist.
2. Symlink (or copy) repo scripts → live locations:
   `scripts/engine/ → ~/.hermes/bot/`, `scripts/operator/ → ~/scripts/`,
   `scripts/sync/state_sync.py → ~/.hermes/bot/`.
3. Restore profile state from `state/manager/` and `state/worker-base/`.
4. Install systemd units from `state/systemd/` (or the top-level `systemd/` dir)
   into `~/.config/systemd/user/`.
5. `systemctl --user daemon-reload`.
6. Seed the crontab from `state/crontab.txt` if not already present.

**Idempotency** is the acceptance bar — run `make ansible` twice; the second
run must report zero changes. See [ROLES.md](ROLES.md) for the full role set.

---

## 7. Automatic sync (cron + systemd timer)

State sync runs automatically every 30 minutes:

- **Hermes cron job** — schedule `*/30 * * * *`, script-only (`no_agent: true`,
  no tokens spent), silent unless it errors. Registered via the `cronjob` tool.
- **systemd alternative** — `hermes-state-sync.timer` + `.service` under
  `systemd/`, `Persistent=true` so missed runs catch up on boot.

Both call `python3 scripts/sync/state_sync.py`. Because empty commits are
skipped, a no-change run is silent and produces no commit.

---

## 8. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| **"Permission denied" writing to `~/.hermes/bot/`** | wrong owner / umask on target dir | `chown -R $USER ~/.hermes/bot` |
| **Restore overwrote my `.env`** | you ran `--restore` over an existing secret | impossible by design — tool refuses to touch `.env`/`auth.json`. If it did, the tool is miswired: re-check the exclusion list and report it. Recover the real key from your secrets manager. |
| **Secret committed despite policy** | sanitiser missed a new key pattern | immediately `git filter-repo` / force-push to scrub; rotate the exposed key; add the pattern to the exclusion list + sanitiser; add a CI grep. |
| **Cron creates too many commits** | non-empty noise churns the tree | the tool skips empty diffs; if still noisy, check for timestamp/whitespace churn in a synced file and exclude it. |
| **`make state-sync` errors "no module"** | running outside the venv that has deps | activate the venv, or run `python3 scripts/sync/state_sync.py` directly after `pip install -r` (if a requirements file exists). |
| **Broken symlinks after bootstrap** | role copied instead of symlinked, or target moved | re-run `make ansible` (idempotent); manually `ln -sf $(pwd)/scripts/engine/* ~/.hermes/bot/`. |
| **`state.db` (90 MB) staged** | exclusion list / `.gitignore` regression | `git rm --cached` it, confirm `.gitignore` has `*.db`, never commit. |
| **Worktree profiles diverge from repo** | you ran `make sync` expecting *this* tool | `make sync` is the **worktree reconciler**. State sync is `make state-sync`. See §3.2 naming note. |
| **`make bootstrap` prompts infinitely** | `.env` write path missing | ensure `~/.hermes/profiles/manager/` exists; bootstrap creates it, but a read-only home breaks step 4. |
| **`--restore` refuses to overwrite a live file** | by design — restore only fills missing paths | to force, delete the live file first or `cp` manually after reviewing the diff. |

### Debug commands

```bash
python3 scripts/sync/state_sync.py --dry-run     # what WOULD happen
python3 scripts/sync/state_sync.py --diff        # what changed since last sync
git log --oneline --grep='state-sync' | head      # recent sync commits
git ls-files state/                               # what is currently committed
```

---

## 9. Cross-references

- Plan (D-120): [PLAN-state-sync-architecture.md](PLAN-state-sync-architecture.md) — 6 kanban-ready tasks, risk matrix, dependency graph.
- [ROLES.md](ROLES.md) — including the `23-state-sync` ansible role.
- [../DECISIONS.md](../DECISIONS.md) — decision log (D-120).
- [../README.md §State Management](../README.md) — quick-start entry point.
