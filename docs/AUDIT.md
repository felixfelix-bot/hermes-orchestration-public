# AUDIT — hermes-orchestration

> Audit of `~/hermes-orchestration` (ngit remote `relay.ngit.dev/hermes-orchestration`).
> Conducted 2026-06-28 by the `market-chore-cvm-key-management` worker (kanban `t_0ab2d5a2`).
> Scope: uncommitted/unmerged work, indexer (`code_index.py`) health, test suite,
> branch hygiene, and improvement opportunities.

## TL;DR

- **Repo is healthy and well-structured** — 14 numbered Ansible roles, clean
  `playbook.yml`, 51 state-sync tests pass, ngit remote + `git-remote-nostr`
  helper functional.
- **One silent high-impact defect: the semantic code index is empty.**
  `code_index.py` is deployed and its Ollama backend works (768-dim vectors
  confirmed), but `~/.hermes/bot/code_index.db` has **0 chunks** because the
  01:30 nightly build was interrupted mid-transaction (stale `.db-journal`
  present) and the deploy role never rebuilds once an empty DB file exists.
  `SOUL.md` tells the manager to "ALWAYS search the local code index first" — so
  token-optimization strategy ② is silently dead on every task.
- **Two untracked source files** committed in this audit: the FIPS design
  transcript + a new `worktree-lock.sh` utility.
- **One unmerged commit** on `feat/state-sync-bootstrap` (a bootstrap exit-code
  doc fix) and **7 fully-merged feature branches** worth pruning.
- **Environmental:** `/tmp` is `tmpfs … usrquota` and the user's `/tmp` quota is
  exhausted, so `tests/run_idempotency_check.sh` cannot run here (writes 0-byte
  fixtures). Not a repo bug, but the test should be made `TMPDIR`-portable.

---

## 1. Indexer (`code_index.py`) — PRIMARY FINDING

**Was it removed?** No. It lives at `scripts/engine/code_index.py` (9192 B) and is
deployed by `roles/06-token-optimization/tasks/main.yml` (symlink to
`~/.hermes/scripts/`, nightly cron `30 1 * * *`, build-on-first-run). It is also
referenced from `state/manager/SOUL.md:40`, `docs/PLAN-state-sync-architecture.md`,
and `docs/PLAN-multi-project-context-isolation.md:433`.

**Does it work?** The backend works; the index does not.

| Check | Result |
|---|---|
| `scripts/engine/code_index.py` present | ✅ |
| `~/.hermes/bot/code_index.db` present | ✅ (16 KB) |
| `code_index.py stats` | ❌ `Chunks: 0, Repos: 0, Size: 0.0MB, Built: ?` |
| `meta` table rows (`built_at`, `total_chunks`) | ❌ empty |
| `code_index.db-journal` (8720 B, 01:30) | ⚠️ stale — last build **interrupted before commit** |
| Ollama `/api/embeddings` `nomic-embed-text` | ✅ returns 768-dim vector (verified) |

**Root cause (three compounding faults):**

1. **Silent embed failure.** `embed()` (`scripts/engine/code_index.py:44`) catches
   *all* exceptions and returns `[]`; `build()` then skips any chunk whose
   embedding is empty (`if emb:`). So any Ollama hiccup during a build → 0
   chunks, but `build()` still prints "Index built: … 0 chunks" and exits 0.
2. **Ansible swallows the failure.** The build task is
   `failed_when: false` (`roles/06-token-optimization/tasks/main.yml:50`), so an
   empty index never fails the playbook.
3. **No rebuild once a DB exists.** The build is gated
   `when: not index_file.stat.exists` (line 46). The interrupted 01:30 build
   created the DB file (then died before commit), so the role will **never**
   rebuild it — the empty DB is now permanent until someone intervenes.

**Impact:** `state/manager/SOUL.md:40` instructs the manager to
"**ALWAYS search the local code index first** before reading files … saves ~90%
tokens." Every search returns `"Index is empty. Run: code_index.py build"`, so the
manager silently falls back to reading full files. The headline ~70–90% token
saving (role `06-token-optimization` purpose statement) is **not being realized**.

**Recommended fixes (priority order):**
1. `build()`: fail loudly when `total_chunks == 0` after walking repos
   (`sys.exit(2)` with a clear stderr message). This alone makes the silent
   failure visible.
2. `06-token-optimization` role: change the build condition from
   `when: not index_file.stat.exists` to a health check — rebuild when the DB is
   absent *or* `stats` reports 0 chunks. Drop `failed_when: false` (or make it
   conditional on a non-fatal rc).
3. `search()`: when the index is empty, print a prominent one-line warning the
   manager will actually notice (it already does, but it's easy to miss in a
   tool flood — consider exiting non-zero so a wrapper can flag it).
4. Recover the live DB: `rm ~/.hermes/bot/code_index.db*` then
   `python3 ~/.hermes/bot/code_index.py build` (backend is confirmed working).
   Investigate why the 01:30 build died (likely OOM/kill — `build()` walks ~46
   repos/worktrees calling Ollama sequentially with a 30 s timeout each; it is
   long and fragile).
5. Add `tests/test_code_index.py` covering the empty-index path and a tiny
   `build → search` round-trip with a stubbed embedder.

---

## 2. Untracked / unmerged work

### Untracked files (committed in this audit — see §6)
- `state/fips-design-transcript.md` — transcript of the FIPS→legacy-internet-gateway
  design session; the source artifact behind master HEAD `d3b065e`
  ("feat: collaborative design session …"). Belongs with the existing tracked
  `state/` artifacts (not gitignored).
- `scripts/operator/worktree-lock.sh` (11.9 KB) — a complete, well-documented
  branch-keyed lock utility for serializing concurrent worktree access across
  boards (`acquire`/`release`/`cleanup`/`status`, flock + atomic writes, TTL +
  dead-PID reclamation). Sibling of `scripts/operator/ensure-worktree.sh`.
  **Note:** appeared mid-audit (mtime 15:44) and is **not yet wired into the
  playbook or `50-spawn-worker`** — a follow-up task should integrate it into the
  spawn flow so the SOUL.md "worktree isolation (mandatory)" rule is enforced
  mechanically rather than by convention.

### Unmerged commit
- `feat/state-sync-bootstrap` has **1 commit not in master**:
  `4d72929 docs(bootstrap): correct exit-code comment to match actual behavior`
  — a correct, verified (`bash -n` + `--dry-run rc=0`) doc fix to
  `scripts/bootstrap_new_machine.sh`'s exit-code header. Low-risk; candidate for
  cherry-pick / squash-merge into master.

---

## 3. Branch hygiene — 7 merged branches + 1 worktree to prune

`git worktree list` shows 8 worktrees; master is the only one with live state.

| Branch | vs master | Action |
|---|---|---|
| `chore/initial-state-import` | 0 ahead ✅ | merged — delete + prune |
| `docs/state-sync-architecture` | 0 ahead ✅ | merged — delete + prune |
| `feat/dispatch-wrapper` | 0 ahead ✅ | merged — delete + prune |
| `feat/state-sync-ansible` | 0 ahead ✅ | merged — delete + prune |
| `feat/state-sync-cron` | 0 ahead ✅ | merged — delete + prune |
| `feat/state-sync-tool` | 0 ahead ✅ | merged — delete + prune |
| `feat/worktree-sync` | 0 ahead ✅ | merged — delete + prune |
| `feat/state-sync-bootstrap` | **1 ahead** | merge `4d72929` first, then prune |

Recommended one-liner after merging the bootstrap fix:
```
git worktree remove /home/fleet/worktrees/*   # per worktree, or git worktree prune
git branch -d <each-merged-branch>
```

---

## 4. Test suite

| Test | Result |
|---|---|
| `tests/test_state_sync.py` + `tests/test_state_sync_cron.py` | ✅ **51 passed** (`~/.local/bin/pytest`, 11.4 s) |
| `tests/run_idempotency_check.sh` | ❌ fails — `Disk quota exceeded` writing fixtures to `/tmp` |

**The idempotency failure is environmental, not a repo bug.** `/tmp` is mounted
`tmpfs (rw,nosuid,nodev,nr_inodes=1048576,inode64,usrquota)` and the user's
`/tmp` quota is exhausted: `echo x > /tmp/f` produces a 0-byte file (rc=1).
Root filesystem itself has 90 G free / 17% inode use — plenty of room; only the
quotad tmpfs is full.

Recommended fix (repo-side, makes the test portable): replace the hard-coded
`/tmp` fixture root with `mktemp -d "${TMPDIR:-$HOME/.cache/tmp}/sstest.XXXXXX"`
(or `TMPDIR=<repo>/.testtmp`) so the test runs wherever there is writable space.
Operator-side: clear the `/tmp` quota (`rm` stale files under `/tmp`).

`pytest` itself is not in the `hermes-agent` venv; it lives at
`~/.local/bin/pytest`. Consider adding it to the venv or documenting the path in
`docs/ROLES.md` / `Makefile` (`make test` target is absent — see §5).

---

## 5. Improvement opportunities (beyond the indexer)

- **Add a `make test` target.** `Makefile` has `ansible`, `state-sync*`,
  `bootstrap`, `sync` but no `test`. A `test:` target wrapping
  `~/.local/bin/pytest tests/` would make the 51-test suite discoverable and
  CI-friendly.
- **Reconcile TODO.md drift.** The top "STATUS (implemented)" banner claims core
  system live (boards created, reconciler → 49 profiles, etc.), but the per-role
  checklists beneath still show those same items as unchecked `[ ]` (e.g.
  `## 20-kanban-boards → [ ] create 1 board per repo`). Either strike the done
  items or mark them `[x]`; the banner/checkbox mismatch will mislead the next
  reader about what's actually pending.
- **Surface the indexer health in monitoring.** `10-monitors` runs `zai-watch`
  + `disk-watch`; adding a one-line `code_index` chunk-count check
  (`python3 ~/.hermes/bot/code_index.py stats | grep -q 'Chunks: 0'` → alert)
  would have caught the empty-index regression immediately instead of letting it
  silently degrade token spend.
- **Document the ngit push path.** Push works via the `git-remote-nostr` helper
  (`/usr/local/bin/git-remote-nostr`, ngit 2.1.0) against the `nostr://` remote.
  This isn't called out in README/STATE-SYNC; a one-liner in `docs/STATE-SYNC.md`
  ("pushes go through ngit; ensure `ngit account` is logged in") would help a
  fresh machine bootstrap.

---

## 6. What this audit changed

Committed to `master` (commit message `chore(audit): commit untracked artifacts + add docs/AUDIT.md`):
- `state/fips-design-transcript.md` (new — design-session transcript)
- `scripts/operator/worktree-lock.sh` (new — worktree lock utility; not yet wired in)
- `docs/AUDIT.md` (this file)

Not changed (recommendations for follow-up tasks, not executed here):
- Indexer fix (§1), branch prune (§3), `make test` (§5), TODO reconciliation (§5),
  bootstrap commit merge (§2). Push attempted; see commit/run metadata.
