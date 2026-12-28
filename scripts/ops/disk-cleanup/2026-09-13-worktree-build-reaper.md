# Guarded worktree build-artifact reaper — 2026-09-13

Kanban: `t_f841919b` (parent `t_f978b464`), branch `ops/disk-cleanup-2026-09-12`.

## Why

Every kanban task gets a fresh git worktree. Each one installs ~0.1–1.0 G of
`node_modules` (bun/npm) and/or builds a multi-GB `target/` (cargo), `.pio/`
(PlatformIO) or `build/` tree, and nothing prunes those trees when the task
finishes. That is why `/` reached CRITICAL three times in four days
(`t_2c530663` 09-09, `t_dcee015c` 09-10, `t_f978b464` 09-12) and why each
safe-tier cache sweep bought only 48–72 h.

Card premise correction (measured by the parent, re-confirmed here):
`node_modules` is **14.3 G over 61 dirs**, not 43 G; `.pio` 2.2 G;
`build/` 1.7 G; `.venv` 0.4 G. Budget the reaper on **single-digit GB** per
night, not ≥30 G. The daily fill rate is ~1–2 G/h from many sources (live
Hermes/bot DBs, docker images, tool caches), so this reaper is one of several
sinks, not the whole fix.

## What was built

| file | purpose |
|---|---|
| `scripts/ops/disk-cleanup/worktree-build-artifact-reaper.sh` | executable guard/wrapper: lock, headroom gate, plan, JIT re-verification, logging, watchdog stdout contract |
| `scripts/ops/disk-cleanup/reaper_plan.py` | policy engine: reads **every** board DB, decides DELETE/SKIP, never deletes |
| `scripts/ops/disk-cleanup/reaper-audit.sh` | post-hoc audit of a plan: du, mtime, every card that claims the path *or an ancestor*, open fds, live procs |
| `tests/make_reaper_fixture.py`, `tests/test_worktree_reaper.sh` | hermetic fixture + 39 assertions (HOME and kanban root redirected; touches nothing real) |

### Safety contract (structural, not by convention)

The only paths the reaper can ever delete are `<workspace>/{target,node_modules,.pio,build}`.
It never deletes a worktree, repo, DB, docker volume or user file. In addition a
tree is only planned for deletion when **all** of these hold:

1. the workspace is under an allowed root (`~/worktrees`, `~/reviews`,
   `<kanban>/boards`, `~/.hermes/.worktrees/<task>`, `*/.worktrees/*`) or is a
   board workspace path;
2. no card claims it as `workspace_path` with status `running/ready/review/todo`
   (any card, any board — 172 DBs scanned); a nested tree under an active or
   blocked workspace is protected too (`skip:protected(<ws>)`);
3. shared/long-lived workspace kinds (`dir`, and anything that is not
   `worktree`/`scratch`) are never reaped — those are live instance checkouts;
4. it is not listed in `~/.hermes/kanban/reaper-protect.txt`;
5. `blocked` cards are **policy-gated**: skipped by default
   (`blocked-needs-policy`), eligible only with `--include-blocked` *and*
   untouched for `--blocked-stale-days` (default 14) — see “policy question”;
6. no card at all (orphan) is eligible **only** if every board DB was readable —
   an unreadable board disables orphan eligibility entirely (fail-safe); zero
   readable boards is a hard error (exit 2), because a reaper that cannot see
   card state cannot tell a running workspace from an orphan;
7. the tree itself is untouched ≥ `--stale-days` (default 7, hard floor 48 h)
   *and* contains no entry newer than that (`find -newermt`);
8. no open fd anywhere inside it (one global `lsof -u $UID -Fpn` pass during
   planning, plus a per-tree `lsof +D` re-check immediately before `rm`);
9. no process whose cwd is inside it and no process whose cmdline mentions it;
10. no git-tracked content inside it; symlinked trees are never followed;
11. `--min-size-mb` (50) and `--budget-mb` (8000) caps apply, and the run is a
    no-op while free space ≥ `--only-if-free-gb` (45).

Dry-run is the default; deletion needs an explicit `--execute`. Every run logs
`df -h /` before/after, the full plan, each `DELETED`/`SKIP-JIT`/`FAILED` line,
and exits non-zero with a single ALERT line on stdout only when something
failed (watchdog contract: silence = healthy).

### Bugs found and fixed during bring-up

The first green run exposed a defect that would have made the reaper a
permanent no-op:

* **JIT holder count false positive** — `holders=$(printf '%s\n' "$lsof_out" | grep -vc COMMAND)`
  counted the single empty line of *empty* lsof output as one holder, so every
  candidate was skipped with `SKIP-JIT open-fds(1)` and nothing was ever
  deleted. Replaced with `count_holders() { grep -v '^COMMAND' | grep -c .; }`,
  plus a `--self-test` that asserts empty output → 0, header-only → 0,
  one holder → 1 (regression-guarded by test §7).
* `lsof +D` stderr is now inspected: non-WARNING stderr ⇒ `SKIP-JIT lsof-stderr`
  instead of silently treating an lsof error as “no holders”.
* the planner now aborts (exit 2) when **no** board DB is readable, instead of
  classifying every workspace as an orphan.
* test/fixture fixes: the fixture built `t_holder` with a fresh directory mtime
  (so the open-fd guard was never reached) and gave `t_todo` a bogus
  `workspace_kind`; the headroom-gate test used a threshold that could never
  gate; the JIT regression had no coverage.

Suite: **39 PASS / 0 FAIL** (`bash tests/test_worktree_reaper.sh`, ~8 s).

## Real run (2026-09-13 05:29 +05:30, default policy = no `--include-blocked`)

Audit of every planned path *before* deletion (full text in
`evidence/2026-09-13-reaper-audit.txt`): 6 × `orphan` (no card on any board
claims the path or an ancestor) and 1 × `terminal:done`; `dir_mtime`
2026-07-08 … 2026-09-04; **0 open fds, 0 live procs** on all seven.

| path | du | verdict | mtime |
|---|---|---|---|
| `~/worktrees/meshcore-2739/.pio` | 1986 M | orphan | 2026-09-04 |
| `~/reviews/market-pr1235/market/node_modules` | 1037 M | orphan | 2026-08-19 |
| `~/reviews/pr1144/repo/node_modules` | 1037 M | orphan | 2026-08-18 |
| `~/worktrees/pr1254/node_modules` | 977 M | orphan | 2026-08-30 |
| `~/worktrees/pr1257-review-fix/node_modules` | 977 M | orphan | 2026-09-01 |
| `~/.hermes/.worktrees/t_fde472a5/target` | 350 M | terminal:done (`microfips`) | 2026-07-08 |
| `~/worktrees/tunnelsats-t1/node_modules` | 130 M | orphan | 2026-09-04 |

Result: 7/7 deleted, 0 failures.

```
df -B1 avail /  25,277,644,800 -> 27,927,113,728   (+2,649,468,928 B = +2.65 G)
df -B1 used  / 211,751,170,048 -> 209,101,701,120  (-2.65 G)
df -h   /   233G 198G 24G 90%  ->  233G 195G 27G 89%
du-accounted 6494 M
```

**Why du says 6.5 G and df says 2.65 G.** Two effects, measured:

* bun/pnpm installers *hardlink* from their global store. In the surviving
  plebeian-market checkouts **20000/20000** sampled files have link count > 1
  (`evidence/2026-09-13-reaper-hardlinks.txt`), so removing the tree's link
  frees no blocks — the cache still owns them (and a reinstall is cheap).
* concurrent fleet growth (the parent measured ~1.8 G/h) partially offsets the
  reclaim. Here it was small: −327 680 B per 30 s at 05:30.

Second dry-run immediately after: **0 DELETE / 74 SKIP** → the reaper is
idempotent (nothing left to reap), see
`evidence/2026-09-13-reaper-idempotency.json`.

## Schedule

Installed in the user crontab, off-peak, canonical (non-worktree) script copy:

```
0 4 * * * /bin/bash $HOME/.hermes/scripts/disk-cleanup/worktree-build-artifact-reaper.sh --execute \
          >> $HOME/.hermes/logs/worktree-build-reaper.cron.out 2>&1 # worktree-build-artifact-reaper
```

Only the *wrapper + policy engine* are copied there; the repo copy
(`scripts/ops/disk-cleanup/`) stays the source of truth. The script is silent
on success and prints one `WORKTREE-REAPER FAILURE: …` line on stdout when a
deletion fails, lsof is unavailable, or the planner cannot read board state —
that line is what lands in `worktree-build-reaper.cron.out`, so alerting can be
attached to it by whichever cron/watchdog layer Felix prefers (no delivery
channel was invented here).

Manual runs:

```
bash scripts/ops/disk-cleanup/worktree-build-artifact-reaper.sh --dry-run --verbose
bash scripts/ops/disk-cleanup/worktree-build-artifact-reaper.sh --execute
bash scripts/ops/disk-cleanup/reaper-audit.sh <plan.tsv> /tmp/audit.txt
```

## Policy question (needs Felix) — `blocked` tier

The card asks: may `node_modules` / `.pio` / `target` be deleted in worktrees
whose kanban task is DONE/blocked/absent? This implementation answers DONE and
absent **yes** (7-day staleness, executed above) and leaves `blocked` **off** by
default pending the decision, because `blocked` is this fleet's dormancy mode —
279 of 307 cards holding a workspace are `blocked`, and treating them as active
protects almost everything.

Recommendation: enable `--include-blocked --blocked-stale-days 14`. At the time
of writing 4 blocked workspaces had eligible trees; the switch costs nothing
until a blocked card's workspace is untouched for 14 days, and a reinstall is
`bun install` / `pio run`. To enable, add `--include-blocked --blocked-stale-days 14`
to the crontab line (or set them in the wrapper defaults).

Out of scope by card instruction (still un-touched, listed for the 09-12
report's separate decisions): `~/.rustup`, `~/.espressif`, `~/.platformio*`,
docker images/volumes, profile/bot live DBs, `opencode.db`, and the
config-pinned `~/.gocache-t9fbe` (root cause: `~/.config/go/env` GOCACHE
override — the fix is `go env -u GOCACHE GOTMPDIR`, needs Felix).
