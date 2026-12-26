# Bare-Metal Restore Procedure

This document describes how to rebuild a Hermes machine (manager or worker)
from a fresh OS install to a fully running Hermes stack, using only a
`git clone` of this repo plus a handful of manually restored secrets.

The restore is driven by `scripts/restore.sh`, which invokes
`ansible-playbook` against `playbook.yml` with the appropriate `--limit`.
It can also perform the checkout itself when given `--clone <url>`.

```bash
bash scripts/restore.sh --help
```

```
  --worker          Set up as a worker node (not manager)
  --check           Dry-run (ansible --syntax-check only)
  --clone <url>     git clone <url> into --dest first, then run from there
  --dest <dir>      Clone target directory (default: ~/hermes-orchestration)
```

Without `--clone` the script runs in place, assuming it is already inside a
checkout of this repo.

---

## 1. What the repo can rebuild automatically

Everything under version control in `hermes-orchestration`:

| Layer                  | Source                                       | Notes                                  |
|------------------------|----------------------------------------------|----------------------------------------|
| Code & roles           | `roles/` + `playbook.yml`                    | 19 ansible roles (17 manager, 2 worker) |
| Inventory              | `inventory.ini`                              | `[managers]` + `[workers]` groups      |
| State sync engine      | `scripts/sync/state_sync.py`                 | live → repo sync (deployed by role 23) |
| Systemd units          | `systemd/*.service` + `*.timer`              | deployed by roles                      |
| Synced state           | `state/`                                     | tracked configs, memories, skills, cron |
| Cron jobs              | `state/crontab.txt` + role tasks             | installed by `00-bootstrap`            |
| Skill / plugin content | `state/manager/`                             | per-profile content                    |

## 2. What must be restored manually (NOT in git)

These live outside the repo or are explicitly git-ignored secrets:

- `~/.hermes/profiles/manager/.env` — z.ai API keys (`ZAI_API_KEY`, etc.)
- `~/.hermes/profiles/*/config.yaml` — if sanitized; restore the real one
- `~/.hermes/profiles/manager/kanban.db` — SQLite kanban DB (from backup)
- SSH host / user keys for connecting to workers
- `~/.hermes/profiles/*/secrets/` — anything stored outside the repo
- Optional: `~/tokens/` cache if you cache provider tokens locally

Secrets are intentionally never committed; see `.gitignore` at the repo root
and the `state/manager/` content filter in `state_sync.py`.

---

## 3. Restore: Manager Node (ThinkPad / full stack)

```bash
# 1. Fresh checkout — either by hand...
cd ~
git clone <origin-url> hermes-orchestration     # or: gh repo clone …
cd hermes-orchestration

# 1b. ...or let the script do the clone for you (it then runs from <dest>):
#     curl -fsSL <raw-url>/scripts/restore.sh -o /tmp/restore.sh
#     bash /tmp/restore.sh --clone <origin-url> --dest ~/hermes-orchestration

# 2. (optional) sanity-check the playbook without applying anything
bash scripts/restore.sh --check

# 3. Apply the full manager stack
bash scripts/restore.sh            # defaults to --limit managers

# 4. Restore secrets manually:
#    ~/.hermes/profiles/manager/.env
#    ~/.hermes/profiles/manager/config.yaml
#    ~/.hermes/profiles/manager/kanban.db

# 5. Enable user services (deployed but not auto-started on bare metal)
systemctl --user enable --now hermes-state-sync.timer
systemctl --user enable --now hermes-dispatch.timer
# (other units enabled by roles as needed)

# 6. Verify
curl -s localhost:9100/health        # monitor (adjust port to your role)
curl -s localhost:9099/quota         # if zai-proxy runs locally
ansible all -i inventory.ini -m ping
```

## 4. Restore: Worker Node (remote box)

From the worker machine:

```bash
# 1. Fresh checkout (or: restore.sh --clone <origin-url> --dest ~/hermes-orchestration)
cd ~
git clone <origin-url> hermes-orchestration
cd hermes-orchestration

# 2. Syntax-check the worker subset of roles
bash scripts/restore.sh --worker --check

# 3. Apply worker roles (00-bootstrap, 76-remote-bootstrap,
#    75-remote-proxy, 50-spawn-worker)
bash scripts/restore.sh --worker

# 4. Restore worker-side secrets (proxy key, etc.)

# 5. Enable worker services
systemctl --user enable --now zai-proxy.service

# 6. Verify
curl -s localhost:9099/quota
```

From the manager you can also re-converge the worker remotely:

```bash
cd ~/hermes-orchestration
ansible-playbook -i inventory.ini playbook.yml --limit workers
```

(Requires SSH key to the worker host already configured.)

---

## 5. Verify the playbook itself before applying

```bash
# Manager role tree only
bash scripts/restore.sh --check

# Worker role tree only
bash scripts/restore.sh --worker --check
```

This runs `ansible-playbook ... --syntax-check` and exits without touching
the system. Use it after editing any role / variable / playbook YAML.

### 5.1 Clean-env test — run this after touching `roles/`, `playbook.yml` or `restore.sh`

The syntax checks above run against your *working copy*, which hides files that
exist on this host but were never committed: git cannot track empty
directories, so a role that exists only as an empty `roles/<name>/` directory
on disk is invisible in a clone. That is exactly how `70-retrospective` broke
every clean restore while the live host looked fine.

```bash
bash tests/clean-env-restore-test.sh
```

It exports the committed tree with `git archive` into a scratch dir with no
`.git`, verifies every role referenced by `playbook.yml` is present in that
export, runs the manager and worker syntax checks, exercises the argument and
failure guards, and finishes with a real `--clone` end-to-end run — all
offline. `KEEP=1` keeps the scratch dir for inspection.

---

## 6. Role ordering reference (manager)

Restored in this order by `playbook.yml`:

1. `00-bootstrap`  — base packages, dirs, cron
2. `05-local-llm`  — local model runtime
3. `06-token-optimization`
4. `06-graphify`   — per-repo code structure graphs
5. `07-agentmemory`
6. `10-monitors`   — health/quota monitors
7. `20-kanban-boards`
8. `21-worktree-sync`
9. `22-priority-gc`
10. `23-state-sync` — daily 3am live→repo sync
11. `30-throttled-daemon`
12. `40-signal-escalation`
13. `50-spawn-worker`
14. `60-reports`
15. `70-retrospective`
16. `80-synergy-prana`
17. `90-treasurer`

Worker nodes only run: `00-bootstrap`, `76-remote-bootstrap`,
`75-remote-proxy`, `50-spawn-worker`.

`70-retrospective` is currently a **tracked no-op placeholder**: its real tasks
are blocked on the Signal delivery path (see `docs/ROLES.md` and `TODO.md`).
The placeholder exists because git cannot track the empty role directory that
made ansible happy on the live host — see §5.1.

---

## 7. Post-restore checklist

- [ ] All systemd user units from `systemd/` are `enabled --now`
- [ ] `hermes-state-sync.timer` fires (check `systemctl --user list-timers`)
- [ ] `ansible all -i inventory.ini -m ping` succeeds
- [ ] Monitor endpoints respond (`curl localhost:9100/health`, etc.)
- [ ] z.ai API key works (`curl localhost:9099/quota`)
- [ ] Kanban DB present and openable
- [ ] First `state_sync.py` run completes and pushes a clean commit

If any role failed mid-run, re-run `bash scripts/restore.sh` — ansible is
idempotent and will only apply the remaining tasks.

---

## 8. See also

- `README.md` — repo overview
- `docs/STATE-SYNC.md` — how `state_sync.py` works and what it tracks
- `docs/ARCHITECTURE.md` — component layout
- `scripts/bootstrap_new_machine.sh` — alternative one-shot bootstrap path
- `playbook.yml` + `inventory.ini` — the ansible inputs
