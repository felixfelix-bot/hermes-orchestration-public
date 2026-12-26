# Credential guard for the live-state → repo mirror

Task: `t_133c6add` (CRED-H2 mirror / H6 regression scan).

## Why this exists

`scripts/sync/state_sync.py` copies live state (`~/.hermes/**`) into this repo
(`state/**`). Whatever the live tree contains ends up committed and, from there,
in every fresh checkout of the repo. The 2026-09-16 credential rotation removed
a set of rotated literals (one retired login password, two published `nsec`
values, three API keys) from the live tree — but a mirror run that predates the
rotation, or a live file that still holds a copy, would silently re-import them.

The guard makes that impossible: the mirror redacts the literal set **before**
it writes anything into the repo.

## What changed

* `state_sync.py` — redaction pass over every text file in the copy set before
  it is written. A binary file that carries a literal is REFUSED, never copied
  verbatim. The marker depends on the path that emits it, so grep for the right
  one: the copy path (`_copy`) returns the action `skip-cred-literal`, and the
  repo-tree healing pass (`redact_repo_tree`) returns the action
  `skip-cred-binary`. Each pass has its own printer: the plan printer tags a
  refused copy row `CRED-BINARY-BLOCKED`, so that label marks the **copy path
  only** — the repo-tree pass reports through `CRED-REPO-SCRUB` with per-file
  `SKIPPED-CRED-REPO` lines and never reaches the plan printer. Every
  rule is accounted for, and the run reports:

  ```
  CRED-AUDIT rules=<n> would_write_files=<n> redacted_files=<n> redacted_occurrences=<n> post_redaction_hits=<n>
  CRED-REPO-SCRUB remaining_after=<n>
  ```

  `post_redaction_hits` and `remaining_after` are the assertions that matter:
  both must be `0` for a copy to be considered clean. A missing, unreadable,
  malformed or EMPTY rule set is FATAL (`CredRulesUnavailable`): the sync
  aborts before writing anything, because a copy made without the literal set
  is exactly the re-import path this guard exists to close. Redaction is only
  disabled by an explicitly injected `cred_rules=[]`, which is what keeps the
  non-rule-file tests hermetic. (Cold cross-family review round 1, finding B1.)

* `state_db_cred_scan.py` — the `state.db` regression scanner. Scans row-level
  values always, and raw file bytes **only with `--apply`** (fts5 shadow tables
  can retain tokens of rows that were already redacted). With `--apply` it heals
  in two ways: the content row is rewritten, and an index that held a literal is
  rebuilt (`INSERT INTO "<root>"("<root>") VALUES('rebuild')`) so the old tokens
  leave the file bytes. That in-pass rebuild is DEFERRED and reported
  (`fts_rebuild_deferred_open`) while a live process holds the DB open, unless
  `--fts-rebuild-live` asks for it anyway. Its closing pass runs `'optimize'`,
  which merges segments and does **not** remove the old token blobs — pass
  `--fts-rebuild` to swap that for `'rebuild'`, which re-derives the index from
  the content table. That closing pass runs only for a DB that no live process
  holds open, and unlike the in-pass rebuild it reports nothing when it is
  skipped, so a live-held DB is repaired only through the in-pass path. A shadow
  index whose `CREATE VIRTUAL TABLE` root is gone is **purged, not re-created**
  (`purge_dead_fts_index` deletes its `_content`/`_data`/`_idx`/`_docsize` shadow
  rows — all of them unreachable without the declaration; the code's rationale is
  that a later repair which re-creates the table would repopulate the index with
  a `rebuild`); orphan fts5 *triggers* are restored from the recovered schema. It
  sets `PRAGMA busy_timeout`, and checkpoints WAL / VACUUMs only for a DB that no
  live process holds open (best effort: the check reads `/proc/<pid>/fd` for
  processes this user can read, so it is a guard rail, not an absolute) — a
  vacuum on a live DB blocks or corrupts an active session.

* `tests/test_state_sync_cred_redaction.py` — 34 tests covering the redaction
  pass, the accounting lines, binary refusal, the missing / malformed / empty
  rule-set abort at BOTH loader and construction time (so no copy can start),
  partially-invalid rule files (the valid entries still load; a file whose every
  entry is invalid aborts through the empty-set check), the CLI entry point of
  BOTH consumers (`state_sync.py` and `state_db_cred_scan.py` are run as
  subprocesses and must exit non-zero without writing or scanning when the rule
  file is missing/empty — including the dry run and the restore), and a static
  AST pin that the entry-point source contains no `try/except -> cred_rules=[]`
  degradation, so the guard can never be silently disabled by a future caller.
  Round-2 findings 2 and 3.

## Running it

```bash
# dry run: report what a sync would do, write nothing
python3 scripts/sync/state_sync.py --dry-run

# scan every profile DB — row-level hits per DB; changes no data. Raw-byte
# (fts5 shadow-table) residue is reported by --apply, not by a bare scan: the
# raw_before/raw_after numbers exist only there. The connection is opened
# read-write (`file:<path>?mode=rw`), so the DB file must be writable.
python3 scripts/sync/state_db_cred_scan.py

# scrub in place (--apply) and rebuild every fts index that held a literal, so
# the old tokens leave the file bytes. Without --fts-rebuild the closing pass
# runs 'optimize', which does not remove them. For a DB that no live process
# holds open, WAL is checkpointed and VACUUM runs under the default
# --vacuum auto for DBs at or under --vacuum-max-mb (default 200); --vacuum
# always forces it regardless of size and --vacuum never skips it — and none of
# it happens while a live process holds the DB open.
python3 scripts/sync/state_db_cred_scan.py --apply --fts-rebuild
```

`state_db_cred_scan.py` takes no `--scan` / `--repair`: the bare invocation is
the scan and `--apply` is the scrub.

The literal set itself is **not** in this repo. It lives in a mode-600 file
outside every checkout; the mirror refuses to run a redaction pass without it.

## Verification recorded for `t_133c6add`

* Landing revision (2026-09-22, re-cut on the scrubbed `master` after the
  CRED-H1 scrub landed): focused suites
  `tests/test_state_sync_cred_redaction.py tests/test_state_sync.py
  tests/test_gate_engine.py` → **109 passed**, 0 failed.
* Round 2 (2026-09-18, after the review-round-1 fixes): the same suites on the
  then-tip → 92 passed, 0 failed. Cold cross-family review round 2
  (`reviewer_model: glm-5.3`, zhipu — different family from the deepseek
  author) → APPROVED, B1/B2/B3 all closed.
* Round 1 baseline: 79 passed, 3 failed — the same 3
  (`tests/test_state_sync_cron.py`, systemd-unit assertions) fail on pristine
  `origin/master` with the same 60 passing, so this change introduces zero
  regressions.
* gitleaks 8.21.2 over the patch and over each deliverable file: no leaks.
* Real dry run on the landing revision (2026-09-22):
  `CRED-AUDIT rules=37 would_write_files=1419 redacted_files=21
  redacted_occurrences=38 post_redaction_hits=0 skipped_binary_files=1`, and
  `CRED-AUDIT repo_tree_files=5251 repo_tree_hits=0`, and
  `CRED-REPO-SCRUB would_redact_files=0 redacted_occurrences=0
  remaining_after=0`. So the live tree still *holds* 38 occurrences that a sync
  would have copied into the repo; the guard redacts every one of them
  (`post_redaction_hits=0`) and refuses the one binary carrier
  (`skip-cred-literal`). `repo_tree_hits=0` is the tipped state: the retired
  literal was scrubbed out of `master` itself on 2026-09-19/20 (PRs #127/#128),
  so no fresh checkout reproduces it any more.
* 82 `state.db` files scanned: `logical_hits=0 raw_hits=0`.

## Follow-up verification — round-2 findings 2 and 3 (`t_cde6f6d5`)

* Focused suites on this revision
  (`tests/test_state_sync_cred_redaction.py tests/test_state_sync.py
  tests/test_gate_engine.py`): **121 passed**, 0 failed. The suite was 109 before
  this follow-up; the 12 added cases are the entry-point and partial-rule-file
  pins.
* Mutation check (`mutant_check.py`, kept out of the repo on purpose — it edits
  copies): four mutants re-introducing exactly the reviewed failure modes are
  each caught by the new assertions — `state_sync.main()` swallowing
  `CredRulesUnavailable` and continuing with an empty rule set,
  `state_db_cred_scan.main()` doing the same, the empty-set check returning `[]`
  instead of aborting, and a partially invalid rule file becoming fatal. 4/4
  caught; without the new tests every mutant passed invisibly.
* Round-2 finding 2 asked for the *real* entry point: the assertion runs both
  CLIs as subprocesses (so no in-process patching can hide a fallback) over a
  missing and an empty rule file, in every mode (`--dry-run`, sync, `--restore`),
  and asserts a non-zero exit, the `refusing to run` message, and that the mirror
  tree stayed empty. A static AST pin asserts the same shape for every module in
  `scripts/sync/` that imports the loader, so a future `try/except -> []` cannot
  land unnoticed.
* Round-2 finding 3 asked for the partially invalid file: valid entries still
  load and still redact end-to-end, while a file whose every entry is invalid
  aborts through the empty-set check (at the loader *and* at construction).
* Round-2 finding 1's class — a marker or flag named in this file that the code
  does not have — recurred in the `Running it` block above: it documented
  `state_db_cred_scan.py --scan` and `--repair`, and the real CLI rejects both
  (`unrecognized arguments: --scan`, exit 2). Corrected to the measured surface:
  a bare invocation is the scan (verified: exit 0, `apply=False`,
  against a throwaway DB) and `--apply --fts-rebuild` is the scrub. The other
  flags are `--rules`, `--db`, `--vacuum`, `--vacuum-max-mb`, `--fts-rebuild-live`,
  `--rebuild-all-fts`, `--busy-timeout`, `--include-all-scopes` and `--json`
  (`--help` is authoritative).
* The same review round returned three further mismatches in the
  `state_db_cred_scan.py` bullet, all corrected against the code: it claimed a
  shadow index with no `CREATE VIRTUAL TABLE` root is *re-created* (the code
  purges the unreachable shadow rows and restores orphan *triggers*); it
  described the fts repair as `'rebuild'` unconditionally (the closing pass runs
  `'optimize'`, which does not drop the old token blobs, unless `--fts-rebuild`);
  and it stated the WAL checkpoint unqualified (it happens only for a DB that no
  live process holds open).
* The credential literal gate reports this tree clean, so the branch pushes
  through the real pre-push hook — no `--no-verify`.
* Cold cross-family review (Gate 2.5 / D-115) is **not** asserted here: the
  verdict, its `reviewer_model:` line and its URL live on the pull request for
  this branch and on the card (D-128 §20), so this section records only what was
  measured in-tree. Do not read a verdict into this file.

Observation, deliberately not changed here: on an unloadable rule set
`state_db_cred_scan.py` aborts through the uncaught `CredRulesUnavailable` (exit
1, the final stderr line names the rule file rather than a clean one-line error),
not through its own `if not rules` guard — that guard is belt-and-braces, because
the loader raises instead of returning an empty set. Fail-closed either way; a
tidy message there is a cosmetic follow-up, not a gap.
