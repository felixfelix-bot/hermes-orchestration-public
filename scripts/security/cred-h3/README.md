# CRED-H3 — retired-credential literal gate (hooks + nightly scan + publish guard)

Card: `t_a21f7693` (H3/H7 of `~/reports/hardening-credential-rotation-2026-09-16.md`).
Delivered 2026-09-18. Companion: `t_133c6add` (H6 — mirror/state.db redaction, holds
`~/secrets/cred-scan-rules.json`, the single source of truth for the literal set).

## What blocks what

| Path | Guard | Where |
|------|-------|-------|
| `git commit` | literal gate on **staged blobs** (fail-closed) | `~/.git-hooks/pre-commit` |
| `git push` | literal gate on **pushed tip trees** (re-publish path) + **added lines in the range** | `~/.git-hooks/pre-push` |
| `git commit`/`push` | class-pattern regex scan — **fingerprints only**, added lines only, `advisory`/`block` tiers (`t_0d27779f`) | same two hooks (GATE 2/3) |
| any repo with its own hook | their hook is **chained**, never silently disabled by the global path | `CHAIN_REPO_HOOKS=on` |
| `ngit-verify-and-publish.sh` (publishes with `--no-verify`, i.e. **no hooks run**) | same literal gate on the tree about to be pushed, before each of its two pushes | `scripts/operator/ngit-verify-and-publish.sh` |
| nightly 03:00 cron | literal gate over every repo's **working tree + committed HEAD tree**, plus the class scan. Always terminates and always writes a report: single-instance flock, per-repo timeout, whole-run deadline, **validated discovery** (a `.git` directory git rejects is not a repo) and **coverage gaps reported, never silent** (a capped per-repo scan is `truncated-p1` + INCOMPLETE + exit 1) | `scripts/security/scan_all_repos_for_secrets.sh` |
| `git push` on a branch whose tree **legitimately carries** a literal (purge list / fixture table / spec key) | the scoped exemption policy — ONE repo × ONE rule id × ONE path, announced and auditable, never applied to added lines | `~/.git-hooks/cred-exempt.txt` (see below) |
| a rule id whose only matches are **documentation/placeholder** values | `cred-needles-exclude.txt` — removes the id from the enforced table, announced on every generation | `~/.git-hooks/cred-needles-exclude.txt` (see below) |

### Which range a push is judged on (`t_3f2c9f1d` finding 3, 2026-09-23)

The ADDED-line gates (pre-push GATE 1b and GATE 3's class scan) must judge **what this
push introduces** — judging commits the remote already has can only refuse a
legitimate push. Observed live on PR #148's first push: the old unconditional
`<lsha>~50..<lsha>` fallback re-scanned 50 commits of inherited history on a
long-lived branch, the class scan then reported pre-existing content, and the push
needed the documented `HERMES_LEGACY_PATTERN_SCAN=off` knob (GATE 1 stayed active).

`range_expr_for()` in `hooks/pre-push` now picks, in order, and says which it used:

1. **the remote sha git handed us on stdin** — exact, it is what the remote has
   (`source=remote-ref`);
2. **`git rev-list <lsha> --not --remotes`** — the remote-tracking refs say what the
   remote already has (`source=remote-tracking`). Strictly better than a merge-base
   against the default branch: it also covers the *other* published branches, needs no
   network, and cannot be fooled by a local default branch that itself carries
   unpublished commits this push is publishing;
3. **`<lsha>~<NEW_REF_WINDOW>..<lsha>`** (conf `NEW_REF_WINDOW=50`, override
   `HERMES_NEW_REF_WINDOW=3`) — the FAIL-CLOSED fallback for a bare-path/URL push or a
   clone that never fetched. Nothing offline can attribute commits there, so the gate
   never guesses looser than before, **but it announces the guess** and names the
   remedy (`git fetch`, or pre-creating the remote ref at the merge-base:
   `git update-ref refs/remotes/<remote>/<branch> <merge-base>`).

Both gates and both notices are asserted by `tests/policyscope.sh` §C.

## Class scan: redaction, add-only ranges, advisory tiers (`t_0d27779f`, 2026-09-23)

Card CRED-H3b. The literal gate was already careful (rule id + len + sha256/12
only); the **pre-existing** class-pattern scan was not: it printed the matched
**line verbatim**, so a refusal reproduced the very retired value it named — into
terminals, tee logs, cron transcripts and Signal wraps. Measured on the live
pre-push hook with git's real argv: 2 needle values printed by the class scan
where the literal gate printed zero.

Every class-scan refusal and report now carries the same shape as the literal
gate: **pattern id + sha256/12 of the match + file + line + match length**. The
matched text is never printed. `tests/cred-h3b-evidence.sh` grades this with
real pushes against local bare remotes, BEFORE (the installer's own backups)
against AFTER (the deployed hooks), and counts needle values in the captured
output.

The pre-push range pass no longer refuses legitimate pushes:

* **Added lines only.** The range was grepped from the full diff, so context and
  REMOVED lines were reported. Any branch whose history merely touched a
  key-shaped line was unpublishable without `--no-verify`.
* **Tiers.** `secret-patterns.txt` marks each pattern with a comment marker:
  `# range:advisory` (a shape that code, prose, doc tables and config all
  produce) or `# range:block` (a shape a real credential has). Advisory hits are
  reported with fingerprints and do **not** block. Knob:
  `LEGACY_RANGE_BLOCK=precise|all|none` (default `precise`; `all` = the old
  behaviour, `none` = report-only).
* **Bounded shapes.** The quoted-assignment rules no longer walk the whole line
  (they matched `api_key = os.environ.get("...")` and 1754-char prose lines), and
  the bare phone rule is assignment-context only.
* **New remote refs are judged on what the push introduces** (`range_expr_for`:
  `git rev-list <sha> --not --remotes`), not on `<sha>~50..<sha>`. The old window
  re-scanned commits that are already published on the remote — public content
  that can only refuse a legitimate push. With no remote knowledge (bare path or
  URL push, repo never fetched) it falls back to the old window, so the change
  narrows the scan and never loosens it.
* **The allowlist is loaded whole.** `LC_ALL=C sort -u` (pre-commit always did;
  pre-push did not). Plain `sort -u` dedupes by the locale's collation, which
  treats strings differing only in punctuation as equal — it silently dropped
  real entries, measured on this card's own push (the scanner's own quoted rule
  text), so a false positive the operator had already allowlisted was reported
  anyway.
* **Fail-closed is unchanged**: an unreadable catalogue, no PCRE, or an invalid
  pattern refuses the commit/push and says so, instead of scanning nothing
  (`hooktest.sh` §10/§11, `realgate.sh` §8). The gate also refused this card's
  own test file until the fixture stopped quoting the rule it tests across a
  single line — that is the property working, not a bug.

The catalogue `secret-patterns.txt` is versioned beside the hooks (regexes only,
no values) and installed by `install-cred-gate.sh`, so the file the fleet reads is
reviewable in git and provably the installed one. It is also excluded by basename
from the scan, like the scan's other data files: a catalogue quotes the shapes it
searches for.

## Discovery & truncation invariants (CRED-H3c, card `t_f750c5b9`, 2026-09-23)

The nightly scan's root cause for "it never finishes" was not the repos: it was
**the home directory being scanned as repo #1**. `/home/fleet/.git` exists as a
directory that is *not* a repository (it holds only `hooks/`; git says
`fatal: not a git repository`). Discovery derived the repo as `dirname(.git)`, so
$HOME became entry 1 of 430, its PASS 1 hit the 180s cap, the capped `grep` output
was used **as if it were complete**, and the run reported `1 (class) / 0 (literal
gate)` after 224s — the pre-fix nightly was measured at >2h25m with no report.

Two invariants now hold, both asserted by `tests/test-litscan.sh`:

1. **A `.git` directory alone does not make a repo.** A candidate is a repo only
   when `git -C <dir> rev-parse --git-dir` accepts it (that also accepts a 0-commit
   `git init` tree, whose working files still need scanning). A candidate git
   rejects gets one of two reported verdicts — never a silent drop:
   * `not-a-repo` — it is an **ancestor of other scan targets**, so its tree *is*
     those entries; scanning it means re-scanning the fleet (the 224s case, and
     `$HOME` is caught by the general rule, not by a hardcoded special case).
   * `damaged-git` — its **working tree is still scanned** (PASS 1 + literal gate
     on disk); only the committed-HEAD pass is impossible. Dropping these would
     have *removed* coverage the pre-fix scanner had. The live fleet has 30 such
     paths (a mutilated `.git` with no `HEAD`: `~/repos/coinos`,
     `~/Downloads/tollgate`, `~/repos/market-pr1056`, …; 29 `damaged-git` + 1
     ancestor skip), all listed in every report.
2. **A capped per-repo call can never look complete.** `rc=124/137` from the
   per-repo timeout is surfaced as `truncated-p1` (also `truncated-p3` for the
   wallet pass, and `p1-error` for a non-benign grep error), listed under
   *Coverage gaps* in the report, and marks the run INCOMPLETE (exit 1) — the way
   PASS 2 already fails closed on `rc>=2`. Benign read skips (vanished file,
   EACCES, symlink loop) are counted and reported without claiming the entry was
   clean. The per-entry tally is also no longer capped by the 20-line display
   limit (a repo with 300 hits used to be reported as 20 hits).
3. **Whole-home coverage is explicit, ordered and opt-in.** `SCAN_HOME_SWEEP=1`
   appends `$HOME` as a **final** entry — the only coverage that sees residue
   outside every repo (a plaintext note in `~/secrets/`, which is how the live
   node-b login note surfaced). It runs last precisely so the most expensive entry
   cannot starve the per-repo work. Its PASS 1 mirrors `cred_gate.sh`'s own
   excludes (`cred-needles.txt`, `cred-scan-rules.json`, …) because the gate's
   table holds the retired literals **by design** and would otherwise report itself.
4. **Per-entry timings are reported** (progress lines carry a `slow entry: Nms`
   marker past 2s, and every report ends with the 5 slowest entries), so "no
   single entry dominates" is a measurement, not a claim.

## Exemption policy — `cred-exempt.txt` (card `t_9388d148`, 2026-09-19; repo dimension `t_3f2c9f1d`, 2026-09-23)

A file whose **purpose** is to carry a retired literal can never become clean, so
the tip-tree scan refused every later push on that branch — including a docs-only
commit that added no literal. Live case: PlebeianApp/market `pr/auctions-bar-a`
(PR #1343) carries 5 retired `hexpriv_*` fixture keypairs in
`e2e/purge-leaked-events.ts` (it signs the NIP-09 deletions for those very keys),
`src/lib/fixtures.ts` (the keypair table) and `e2e/tests/auction-settlement.spec.ts`
(the refund key the settlement test signs with).

The narrow answer is a **policy table**, not `--no-verify` and not an allowlist
entry for a generic word:

```
<repo-glob> TAB <rule-id> TAB <path-glob> TAB <owner-card> TAB <why>   # ~/.git-hooks/cred-exempt.txt
```

* **The first field is a REPO selector** (`t_3f2c9f1d` finding 1). It is matched
  against every **identity key** of the repository the scan runs in: `owner/name` for
  each configured remote that has a host, the same **unqualified** name, and the
  **top-level directory basename** of the checkout. So `market` covers
  `PlebeianApp/market`, `example-user/market`, a bare clone in `./market` and every
  linked worktree of either; `PlebeianApp/market` scopes to one owner; `wt-9` matches
  a worktree checked out under that name. `*` is the **explicit, written-out** opt-in
  to the old fleet-global behaviour — nothing else is fleet-wide. Before this field
  existed the table was fleet-global: a row written for one repo's carrier file also
  exempted that path *name* in every other repo. **The 19 live rows were migrated in
  place** (each got the selector of the repo it was written for; the `market` rows are
  deliberately owner-unqualified because that repo has several owner spellings and
  clones).
* A row that does not apply to this repo is **skipped and counted**
  (`… N row(s) not applicable to this repo`) — never applied. That is the whole
  point. Live A/B of the migration on the fleet trees (2026-09-23, `--tree`/`--path`):
  market clone **11 rows loaded / 8 not applicable**, market worktree 11/8,
  `physical-router-test-automation/tests/browser` 7/12, the `hermes-scripts` worktree
  1/18, `hermes-orchestration` 0/19 — with the **same hits suppressed before and
  after** (10, 10, 1, 0, 0), i.e. the repo dimension removed cross-repo leakage
  without dropping a single legitimate exemption.
* Legacy 4-field rows (no repo selector) still load, as fleet-global, and are
  **warned about on every run** so the migration stays visible.
* Globs match the **repo-relative path**; `*` stays inside one path segment, `**`
  crosses segments, `?` is one non-slash char. A glob that matches every path is
  refused, and a rule id absent from the needle table is inert (warned, not honoured)
  — so a typo can only make the gate STRICTER.
* **The policy never protects an ADDED line, in ANY mode** (`t_3f2c9f1d` finding 2).
  `--staged` now runs what a push runs: one pass over every staged **blob**
  (pre-existing content — the policy applies) **and** one pass over the **ADDED lines
  of the staged diff** (the policy does not). Before this, a commit that added a
  literal inside an exempt path passed pre-commit and was refused only at pre-push —
  the cheapest refusal point was waived for exactly that case. The two now agree
  (`tests/policyscope.sh` §B asserts both the pre-existing pass and the added-line
  refusal at commit time).
* Suppressed hits are **counted and announced**; the hooks call the gate with
  `--quiet`, which keeps stdout clean but still prints the count on stderr.
  Re-audit any artifact with `cred_gate.sh … --no-exempt` (or `CRED_GATE_NO_EXEMPT=1`);
  point the gate at another table with `--exempt-file` / `CRED_GATE_EXEMPT`.
* Withdrawing a policy = deleting its line. Deleting the file is safe: no
  exemptions load and the gate is fail-closed everywhere.
* The installer ships the table **only when the target has none** — it is operator
  data, so a re-install never silently drops a local exemption.

The generic-word workaround (adding `master` / `auctions` / `NDKCashuWallet` to
`secret-allowlist.txt`) was **rejected**: it would blind the class scanner for the
whole fleet to satisfy one repo's docs.

### Pre-commit markdown-table heuristic (`t_9388d148`, same card)

The same card surfaced the *other* half of the block: the pre-commit markdown
scanner armed on any line mentioning a credential word and then flagged **every**
backticked ≥6-char value in the **whole file**, so a docs-only commit to a ~500-line
ADR was refused because of pre-existing table cells (`NDKCashuWallet`,
`NDKZapper`, `auctions-surface`, `master`, `subscribe`). Two changes:

1. **New content only** — the value scan runs over the lines the commit ADDS
   (`git diff --cached -U0`), matching the documented design key of the pre-push
   gate. Arming stays file-wide, because the credential word normally lives in a
   table **header** the commit does not touch (found by `tests/hooktest.sh` §6c —
   restricting the arming check too would disarm the scan and let a new secret row
   through).
2. **Identifier shapes are not secret shapes** — a value whose `.` `_` `:` `/` `#`
   `-` separated segments are each all-letters or all-digits is skipped
   (`NDKCashuWallet`, `PlebeianApp/market#1005`). A value with a segment mixing
   letters AND digits (`hunter2`, `sk_live_51H8x`) or a symbol outside that set
   (`Zq4!kLm9`) still blocks — that is what a credential in a table looks like.

The needle table (`~/.git-hooks/cred-needles.txt`, mode 600, **30 enforced rules**) is
**never committed** — it is regenerated from `~/secrets/cred-scan-rules.json` by
`hooks/build-cred-needles.py`. The gate refuses to run (exit 2) if the table is
missing, truncated or sha-mismatched, and never prints a matched value: findings
carry rule id + length + `sha256/12` fingerprint only. What the fleet enforces, and
what it deliberately does **not**, is the needle-table policy below.

## Needle-table policy — what the fleet enforces (`t_3f2c9f1d` finding 4, 2026-09-23)

**Regenerating the table is not a refresh, it is a fleet-wide policy change**, so it
is explicit and non-destructive:

* a bare `build-cred-needles.py` writes `<table>.candidate` + a masked **DELTA**
  (ids that would newly block / stop blocking / are re-keyed) and leaves the live
  table untouched; replacing it requires `--install`. The installer uses `--install`
  (that is a deliberate install), and `--check` is read-only.
* the enforced set is **30 literals** — the set the exemption policy was written
  against. The source JSON had grown to **37** (CRED-H2/H6 added 7
  `hexpriv_doc_20260920_*` ids on 2026-09-20), and installing those 7 was measured to
  **refuse legitimate trees**: with them in the table, `cred_gate.sh --tree HEAD`
  returned `rc=1` on `hermes-orchestration` itself (10 hits) and on the market clone
  (2 hits, in `.github/workflows/e2e.yml` + `e2e/test-config.ts`) — the same trees the
  30-rule policy reports clean. The 7 ids match **762 files** on this host (738 under
  `~/worktrees`, 24 under `~/reports`) plus 2998 rows / 5623 occurrences in the local
  `state.db` transcripts (H6 re-scan, 2026-09-22). Characterised masked (length +
  character class only): five are near-constant placeholders (2-4 distinct hex
  characters, 60-63 of 64 identical) and one is the secp256k1 **"small integer" test
  vector** (63 of 64 characters identical) that occurs 13× in each vendored
  `libsecp256k1/src/wycheproof/ecdh_secp256k1_test.json` — third-party test data and
  CI placeholders, with nothing to purge.
* the decision therefore lives in a **versioned, reviewable policy file**,
  `hooks/cred-needles-exclude.txt` → `~/.git-hooks/cred-needles-exclude.txt`:
  `<rule-id> TAB <owner-card> TAB <why>`, **rule IDs only — never a literal** (which is
  why it can be committed). Every generation prints `EXCLUDED (n) …` and stamps
  `# excluded=n exclude_sha256=…` into the table header, so the gap between the source
  JSON and the enforced table is **auditable instead of silent** — before this file the
  7 were simply absent with no record of why, and `--check` reported
  `CHECK: table is STALE vs source` forever. Re-enforcing an id = delete its row, then
  `python3 ~/.git-hooks/build-cred-needles.py --install`; a row naming an unknown id is
  warned about as inert, a malformed row is ignored — both can only make the gate
  stricter. `tests/policyscope.sh` §D asserts the whole mechanism (candidate not
  installed, delta named, `--check` current, stale table detected, `--install` writes
  the generated set).
* **Residual risk, recorded.** Excluding the `hexpriv_doc_20260920_8D3F031A` pair (a
  full-hex-alphabet, real-looking key that is published on purpose inside the fleet's
  own `devops/travel-data-audit/references/node-b-audit-2026-07.md` docs, repeated in
  the `hermes-orchestration` / `hermes-manager-skills-publish` / `key-migration`
  copies) means the gate does not detect that value anywhere — including in a new
  file. It was not detected before this card either (it was absent from the 30-rule
  table), so this file changes no detection that ever ran, but the value is a
  documentation example, not proof of a purge: if a future rotation wants it enforced,
  re-enforce the pair and exempt its documentation carriers per repo (the repo-scoped
  table above now supports exactly that), or confirm it against the vault.

## Install / control

```bash
scripts/security/cred-h3/install-cred-gate.sh --activate    # install + turn on fleet-wide
scripts/security/cred-h3/install-cred-gate.sh --deactivate   # turn off (files stay)
git config --global core.hooksPath                           # current state
git <commit|push> --no-verify                                # deliberate, audited exception
```

## Re-verify (each harness prints PASS/FAIL and never prints a literal)

```bash
tests/hooktest.sh       # 105 assertions: gate units, real commit/push refusal, the
                        # class-scan redaction (fingerprint only) and the add-only
                        # range pass, the tier knob, allowlist entries starting with
                        # '-', fail-closed table handling, repo-hook chaining, the
                        # markdown-table heuristic
                        # (new content only; identifier cells not false positives;
                        # a NEW secret-shaped row still refused), the
                        # cred-exempt policy (announced, auditable via --no-exempt,
                        # never applied to an ADDED literal) and that a repository's
                        # vendored .githooks copy has not drifted from the gate (§14)
tests/realgate.sh       # 34 assertions: same, through the REAL global git config
tests/publishgate.sh    # 15 assertions: the publish script refuses a dirty tree
                        # before either of its two --no-verify pushes (stubbed relay)
tests/test-litscan.sh   # 38 assertions: the nightly literal pass sees working-tree
                        # AND committed-HEAD residue, ignores clean repos, redacts
                        # class-pattern excerpts, takes the lock, emits progress,
                        # does not clobber the production report, and masks
                        # class-SHAPED values that are not in the needle table.
                        # CRED-H3c added: a malformed `.git` (the live $HOME shape)
                        # is reported as not-a-repo and NOT scanned as the home
                        # directory; a 0-commit repo is still scanned; a
                        # non-ancestor damaged `.git` keeps its working-tree scan;
                        # a cap-killed PASS 1 becomes `truncated-p1` + INCOMPLETE +
                        # exit 1 with its PARTIAL output kept and attributed; and
                        # SCAN_HOME_SWEEP=1 reaches residue outside every repo and
                        # runs LAST (three scanner scenarios, deterministic — the
                        # cap is forced with a `grep` test double, not real speed)
                        # (this harness grades the scanner shipped beside it, not a
                        # hardcoded live path — see the limitations below)
                        # The fixture home is UNIQUE PER RUN (`mktemp -d
                        # /tmp/litscan-fixture.XXXXXX`): a fixed path made two
                        # concurrent harness runs clash inside one fixture, and the
                        # "clean repo is not reported" check is anchored on finding
                        # SECTION HEADERS (`^### <name>( |$)`) so a clean repo
                        # legitimately appearing in the `## Timings` table cannot
                        # trip it — both found by running the harness twice at once
                        # (2026-09-23, one run collapsed to 9 passed / 28 failed).
tests/policyscope.sh    # the POLICY SCOPE (card t_3f2c9f1d): A exemption rows are
                        # repo-scoped — a row is honoured only in the repo it names, the
                        # same rule+path is refused in another repo, `*` is the explicit
                        # fleet-global opt-in, a legacy 4-field row still loads and warns,
                        # an unknown rule id is inert, an owner-qualified selector and a
                        # worktree basename both match, a match-everything selector is
                        # refused, `--no-exempt` re-audits; B the policy never protects an
                        # ADDED line — a pre-existing carrier passes `--staged` with the
                        # suppression announced, the same path ADDING a literal is refused
                        # at commit time AND in `--range`, and `--text` cannot be covered
                        # by a path glob; C the range choice for a pushed ref — remote sha
                        # beats `--not --remotes` beats the announced fail-closed window,
                        # the window is configurable, and the notice names the remedy;
                        # D the needle table is never regenerated blind — a bare run writes
                        # a candidate + a masked delta, `--check` is current/stale,
                        # `--install` writes the generated set, excluded ids are absent
                        # from the table and announced. Hermetic (`mktemp -d`), and the
                        # last assertion greps every captured byte for a needle value.
```

Ops knobs (env; the defaults are the full nightly behaviour): `SECRET_SCAN_REPORT`,
`SECRET_SCAN_LOCK`, `SCAN_FILTER`, `SCAN_LIMIT`, `SCAN_TIMEOUT` (per repo, 180s),
`SCAN_DEADLINE` (whole run, 10800s), `SCAN_NO_PRUNE=1`, `SCAN_HOME_SWEEP=1`
(append $HOME as a final entry; the only coverage of residue outside every repo)
and `SCAN_HOME_SWEEP_TIMEOUT` (per call for that entry, 900s). Gate knobs:
`CRED_GATE_EXEMPT` (alternate policy table), `CRED_GATE_NO_EXEMPT=1` (audit the raw
gate), `CRED_GATE_NEEDLES`, `CRED_GATE_MAX_HITS`, `CRED_GATE_RANGE_NOTICE=1`
(print which range GATE 1b/GATE 3 judged for every pushed ref). Pre-push knob:
`NEW_REF_WINDOW` in `cred-gate.conf`, overridable per invocation with
`HERMES_NEW_REF_WINDOW` (the fail-closed window for a ref with no remote knowledge).

Last run: 2026-09-23 (card `t_3f2c9f1d`, policy scope) — hooktest **62/62**,
publishgate **15/15**, test-litscan **38/38**, policyscope **52/52**, and realgate
**12/13**: the single failure is the pre-commit class scan printing the matched value,
which is **not this card's** — it reproduces only with the CRED-H3b
`~/.git-hooks/secret-patterns.txt` deployed live today at 01:20 (PR #153, card
`t_0d27779f`, still open, carries the redaction half) and does NOT reproduce with that
file's pre-H3b `.bak` copy; attribution probe in
`~/reports/cred-h3-policy-scope-2026-09-23/`. Versioned hooks byte-identical to the
deployed set (8/8, now including `cred-needles-exclude.txt`), and
`cred_gate.sh --tree origin/master` on `hermes-orchestration` back to `rc=0` (30
literals enforced, 7 excluded) after the 7-rule regression was reverted.
2026-09-23 (CRED-H3c) — all four on the revision of `t_f750c5b9`:
hooktest **62/62**, realgate **13/13**, publishgate **15/15**, test-litscan
**38/38** (128 assertions, 0 failed); the harness also passes when two copies run
CONCURRENTLY (the fixed-fixture clash was found that way — both runs 38/38, so the
harness can be re-verified while another run is in flight). 2026-09-22 — same four
on the revision landed by PR #148: 62/13/15/17 (107 assertions). 2026-09-19 — hooktest 62/62 (after the
markdown-heuristic and cred-exempt work of `t_9388d148`). 2026-09-18 — hooktest
41/41, realgate 13/13, publishgate 15/15, test-litscan 14/14 (all four re-run
after the redaction change below).

## Fleet-node deployment coverage (card `t_ea3c845b`, 2026-10-09)

Which hosts actually RUN the gate, measured — not assumed. `hooktest.sh` grades a
*staged* revision; `tests/fleetnode-acceptance.sh` (added by this card) grades the
**deployed** set on the node it is run on and touches only a synthetic literal
(one random value in a scratch table via the supported `CRED_GATE_NEEDLES`
override). Run it on the node: `bash tests/fleetnode-acceptance.sh`, exit 0 = the
gate is live there. Its 6 checks: activation, benign commit allowed, chained
repo-local class-pattern hook still blocks, synthetic literal blocked at commit,
push dry-run blocked.

| host | `core.hooksPath` | deployed set vs this tree | needle table | `build-cred-needles.py --check` | `fleetnode-acceptance.sh` |
|---|---|---|---|---|---|
| `CobradorWave` (fleet) | `~/.git-hooks` | byte-identical (9/9 shas) | `count=30 sha256=5308918830…`, mode 600 | `up to date (enforced=30, excluded=7)` | **6/6 PASS** |
| `fleet-DQ05proplus` (fleet) | `~/.git-hooks` | byte-identical (9/9 shas) | `count=30 sha256=5308918830…`, mode 600 | `up to date (enforced=30, excluded=7)` | **6/6 PASS** |
| `node-e` / `node-f` (fleet, store nodes) | `~/.git-hooks` | engine+hooks byte-identical; **`LITERAL_GATE=off`** in `cred-gate.conf` and **no `cred-needles.txt`** | absent | n/a (rule source `~/secrets/cred-scan-rules.json` lives only on the fleet hosts) | 4/6 — the two literal cases are structurally inapplicable |

node-b was the gap this card closed (`t_d2b067fb` §5 finding 2): it had only the
class-pattern hooks, and those cannot match an 11-char password or a 57-char slug.
It now carries the full set, byte-identical to this tree, `core.hooksPath`
global, and passed the acceptance harness end-to-end on 2026-10-09. The
installer is idempotent (`install-cred-gate.sh` keeps an existing
`cred-exempt.txt` / `cred-needles-exclude.txt` and backs up any file it
replaces), so re-running it on a node is safe.

**Known limitation — the store nodes are OUT of literal-gate scope, by
configuration.** On `node-e`/`node-f` `LITERAL_GATE=off` and no needle table is
deployed, deliberately: the needle table IS the retired-literal set, and the rule
source (`~/secrets/cred-scan-rules.json`) is provisioned only on the fleet
hosts. Residual risk, named explicitly: **a retired literal committed on a store
node would not be caught by GATE 1** — only the class-pattern GATE 2 and the
GATE 3 repo-hook chain run there, so a rotated password / slug-shaped literal can
be published from those two hosts. Widening coverage means shipping the retired
literals (or a rule source) to a third host family, which is an operator decision
tracked in card `t_95597418`, not an installer default.

Note on the wording of the acceptance criterion: `--check` is a flag of
`build-cred-needles.py` (it compares the deployed table with its source and prints
`up to date (enforced=N, excluded=M)`); `cred_gate.sh` has no `--check` — it
verifies the table's own `# count=` / `# sha256=` header on every invocation and
fails closed if the file is missing, short, or edited.

## Policy decisions — the round-1 limitations, closed (card `t_3f2c9f1d`, 2026-09-23)

The cold cross-family review round 1 (`glm-5.3`, zhipu; author family deepseek) filed
findings that were **policy**, not code, and recorded them here as "Known limitations".
This card decides each one; the date is the decision date, the evidence is the section
named in each item.

1. **The exemption table had no repo dimension** — FIXED (`hooks/cred_gate.sh`,
   `hooks/cred-exempt.txt`). First field is a repo selector matched against every
   identity key of the checkout; a row that does not apply is skipped and counted;
   `*` is the explicit fleet-global opt-in; the 19 live rows were migrated in place.
   Decision: **a repo field, not per-repo tables** — every consumer (pre-commit,
   pre-push, the nightly scan, the publish guard, the installer) already reads one
   file at one path, and identity-key matching covers fork/upstream remote sets and
   worktree directory names without a second registry to keep in sync.
2. **`--range` never honoured exemptions while `--staged` did** — FIXED by making
   commit time refuse what push time refuses, **not** by loosening the range
   (`hooks/cred_gate.sh` staged mode now runs a blob pass and an added-line pass).
   Decision: **symmetric by refusing the introduced line in `--staged` too**; a
   `--range` exemption would have re-opened "add the literal, then commit it".
3. **Pre-push GATE 1b fell back to `lsha~50..lsha` for a new ref** — FIXED
   (`hooks/pre-push`, `range_expr_for`): remote sha → `git rev-list <lsha> --not
   --remotes` → announced fail-closed window. Decision: **a merge-base against the
   local default branch was rejected** (that branch can itself carry unpublished
   commits this push is publishing, so it can under-attribute); `--not --remotes`
   needs no network and also covers the other published branches.
4. **The deployed needle table was stale vs its source (30 vs 37)** — DECIDED and
   made auditable (`hooks/build-cred-needles.py`, `hooks/cred-needles-exclude.txt`).
   The 7 grown `hexpriv_doc_20260920_*` ids are documentation/placeholder values:
   enforcing them measured `rc=1` on `hermes-orchestration` itself (10 hits) and on the
   market clone (2 hits), and they match 762 files on this host. Decision: **enforce
   the 30 the exemption policy was written against, exclude the 7 through a versioned
   rule-id-only policy file, make `--check` report `up to date (enforced=30,
   excluded=7)` instead of STALE-forever, and require `--install` for any table
   change**; the residual risk for the one real-looking pair is recorded in the
   needle-table policy section.

Artifact of the round-1 review: `~/reports/reviews/key-security-t_a21f7693-crossfamily-glm.md`.
This card's evidence: `~/reports/cred-h3-policy-scope-2026-09-23.md` plus the masked
probes in the same directory (`probe-impact.out`, `probe-docids.py`,
`measure-{before,after}-revert.out`), and the harness `tests/policyscope.sh`.

`t_9388d148` acceptance, measured end-to-end on the live PlebeianApp/market
`pr/auctions-bar-a` tree (5 retired literals in it, remote tip already at the
pre-push tree): a docs-only commit was accepted by `pre-commit` **without**
`--no-verify` (`adbbb9bc`), and the follow-up `git push` exited 0 with the hooks
live, announcing `11 pre-existing hit(s) suppressed by the cred-exempt path
policy` — remote tip == local HEAD.

Every harness works in a `mktemp -d` scratch dir (override with `CRED_HOOKTEST_WS`,
`CRED_PUBLISHGATE_WS`, `CRED_LITSCAN_WS`), so they keep running after the card's
scratch workspace is reclaimed.

## Notes / known residue

* **The home directory was the scanner's "repo 1"** (root-caused and fixed on
  `t_f750c5b9`, 2026-09-23 — this is the real reason the nightly "never
  finished"). `/home/fleet/.git` is a directory holding only `hooks/`, which
  git rejects (`fatal: not a git repository`); discovery derived the repo as
  `dirname(.git)`, so `$HOME` became entry 1 of 430 and burned ~224s (PASS 1
  capped at 180s, the truncated output used as if complete) before a single real
  repo was reached. The stray has since been renamed `.git.stray-2026-09-18` and
  is kept as evidence — nothing depended on it: `core.hooksPath` is
  `~/.git-hooks`, and a `grep -rn` over the hooks, scripts and reports found no
  reference. Discovery is now validated (see the invariants above), so a stray
  `.git` anywhere is *reported* and can never turn the whole home into a scan
  again. Fixing it also exposed coverage the fleet had been relying on by luck:
  **30 paths whose `.git` is mutilated (no `HEAD`)** — 29 keep their working-tree
  scan as `damaged-git`, 1 (`~/repos/q21_e2e`) is an ancestor of nested repos and
  is only reported. Every one is printed by each run and listed in the report.
* **Residue the home-as-repo entry was the only coverage of** (why
  `SCAN_HOME_SWEEP=1` exists, and why it earns its keep): a plaintext
  `~/secrets/node-b-fleet-login-2026-09-16.txt` carried the live DQ05 login AND
  the retired vault-master literal. Retired in this card — the vault already held
  every field with richer notes (`secrets.kdbx` → "DQ05 fleet login+sudo");
  the file is now a `RETRIEVE_FROM_VAULT` pointer (mode 600) and `~/secrets` is
  mode 700. Still open in the same family, routed to follow-up card
  **`t_e61c9c0b`**: 3 × `~/secrets/cred-scan-rules.json.bak-*` (older copies of
  the needle SOURCE — 14 rule ids of plaintext literals) and **26 files under
  `~/reports/`** that the gate flags (scrub patches carry the literal on their `-`
  lines by construction, plus CI/precommit logs).
* **What the validated sweep costs and how it reads** (measured live 2026-09-23,
  4 cores, load ≈4): 548 `.git` directories discovered → 499 entries scanned
  (29 `damaged-git`, 1 ancestor skip) → full run reaches the literal pass with
  per-entry timings in the report; the slow entries are the `.git/{modules,worktrees}`
  and `.hermes/*` ones (~14-19s), each bounded by `SCAN_TIMEOUT` and each reported.
  `SCAN_HOME_SWEEP=1` stays OFF in the nightly cron on purpose: it walks
  `~/worktrees` and every sibling tree, so it is the most expensive entry and
  normally the one that hits its cap (which the report then says out loud).
* **Unversioned hook edits (found and closed on `t_9388d148`, 2026-09-19).** The
  `cred-exempt` policy work had been applied straight to `~/.git-hooks/` while the
  versioned `hooks/` copies stayed a day behind, so `install-cred-gate.sh` would
  have silently reverted it. Every hook change must be made in
  `scripts/security/cred-h3/hooks/` and installed with the script — check with
  `for f in pre-commit pre-push cred_gate.sh cred-gate.conf cred-exempt.txt
  cred-needles-exclude.txt; do cmp -s hooks/$f ~/.git-hooks/$f || echo DIFFERS $f; done`.
* **The live pattern file can outrun the live hooks (found 2026-09-23, card
  `t_3f2c9f1d`).** `secret-patterns.txt` is NOT versioned in `hooks/` (it is operator
  data, deployed only), so a card that deploys it *before* its hook half lands leaves
  the fleet in a state where the class scan fires with no redaction. Concretely, the
  CRED-H3b file (`~/.git-hooks/secret-patterns.txt`, mtime 2026-09-23 01:20, with
  `# range:block|advisory` tiering and its tightened password pattern) makes
  `pre-commit` refuse a staged `SUDO_PASSWORD="…"` line **and print the matched line
  verbatim** — exactly the leak card `t_0d27779f` fixes, whose PR #153 is still open.
  Measured with one fixture against the deployed file versus its
  `.bak-20260923002336` predecessor: leaked / clean. Not fixed here (it belongs to
  that card) — recorded so this revision's `realgate` 12/13 is attributable instead of
  mysterious.
* `core.hooksPath` had been **unset** since 2026-08-31, so the fleet hooks were
  dormant; it is now set to `~/.git-hooks`.
* **Vendored repo hooks are chained on top of the fleet gate** (`t_0d27779f`,
  2026-09-23). The fleet pre-push chains the repository's OWN hook (GATE 4) unless
  it recognises it as itself, so a repo that vendors a copy under `.githooks/`
  runs that copy in addition — and this repo's copy had drifted behind the fleet
  revision, re-imposing the old behaviour on every push: it printed the matched
  line verbatim (a refusal reproducing a retired value) and judged
  `<sha>~50..<sha>` instead of the range the push introduces. The copy is still
  shipped as the standalone fallback for a host without the fleet gate, so the
  property is byte-equality with `hooks/`, not deletion: `scripts/install-hooks.sh`
  now prefers `${GIT_HOOKS_DIR:-$HOME/.git-hooks}/<hook>` when it is installed and
  `tests/hooktest.sh` §14 fails if the vendored copy drifts again.
* The retired literals were also present in the hooks' own `secret-allowlist.txt`
  (2 whole-line nsec entries). That both put a copy of a rotated key on disk and
  taught the *class* scan to stay quiet about it — masked to
  `<RETIRED-CREDENTIAL-WITHHELD>` (tool: `tests/mask-cred-literals.py`).
* `ngit-verify-and-publish.sh` had a bug that made the whole publish flow
  unreachable: two embedded python filters used a bare `except:`, which swallows
  the `SystemExit` raised by `sys.exit(0)`, so the state-event check could never
  return `FOUND` and the script always aborted at step 2 (before any push). Fixed
  to `except Exception:` — without that fix the new pre-push guard was dead code.
* The pre-existing allowlist matcher in the two hooks called
  `grep -qF "$allowed"` with no `-e`/`--`, so any allowlist entry beginning with
  `-` (the PEM pattern text the scanners must quote) made grep treat it as an
  option, exit 2, and be **silently inert** — the hooks blocked their own pattern
  catalogue. Fixed to `grep -qF -e "$allowed" --` (hooks + the markdown-table
  path) and asserted in `tests/hooktest.sh` §5, which also proves the entry does
  not blind the literal gate.
* The nightly scanner could never produce a report on the real fleet: it runs
  under `set -euo pipefail` and truncated its per-repo excerpts with a
  `| head -N` **inside a command substitution**, so as soon as one repo's output
  exceeded the 64 KiB pipe buffer `head` exited early, the producer took SIGPIPE,
  `pipefail` surfaced 141 and `set -e` aborted the run — before line 156, where
  the report is written. Measured live: `SCAN_RC=141`, `/tmp/secret-scan-report.md`
  left holding the *previous* (fixture) content. Fixture-sized runs never trip it,
  which is why the harness was green. Both truncations now use `awk 'NR<=N'`
  (reads to EOF, no SIGPIPE); reproduction: `repro-sigpipe.sh` in the card
  workspace, original shape rc=141 vs fixed rc=0.
* Repos whose committed tree still carries a literal (e.g. `hermes-orchestration`
  `master`, 24 files, tracked by other cards) are now **refused at push**. That is
  a true positive: scrub the branch or push the scrub branch instead.
* The nightly report (and therefore the cron log and the Signal message) used to
  carry literal values: PASS 1 pasted its raw `grep -rn` matches. Measured live on
  2026-09-18, a 33-repo filtered run reported `class: 20` and put **5 lines holding
  needle values** into `/tmp/secret-scan-report.md`. Excerpts now go through
  `hooks/redact-needles.py` (rule id + len + `sha256/12`, hash convention identical
  to `cred_gate.sh`); if that filter is unusable the matched text is dropped
  entirely. Re-run after the fix: 0 leaked values, and the fixture's new
  `class_leak` repo keeps that path under assertion (a literal that *also* matches
  a class pattern — the case the old harness could not reach).
* **The needle layer was not enough (found 2026-09-18, same card, after the
  completion above).** `redact-needles.py` only knew the 30 retired literals, so
  every *other* credential-shaped value went into the report verbatim. The live
  attachment carried **8 such values** — `Bearer sk-xxxx…` (a doc placeholder),
  `npub_to_x_only("nsec1vrk…")` (a Rust test fixture) and five
  `"nsec_hex": "0000…0001"` rows — none of which is in the needle table, all of
  which the gate's own detector flags. The filter now has a second layer that
  masks class shapes (nsec1…, sk-…/`sk-or-v1-…`, `ghp_…`, `syt.…`,
  `[0-9a-f]{32}.…`, PEM private-key headers, keyword-anchored 64-hex) as
  `<redacted class=<name> len=<n> sha256/12=…>`, keeping `path:line` attribution.
  Same detector set, same 33-repo input: **8 hits before → 0 after**; the harness
  grew a `class_shape` fixture (synthetic, built in Python so the test file holds
  no credential-shaped literal) and fails on the pre-fix filter.
  Note the class layer also masks scanner false positives such as
  `ta<sk>-description` matched by the pre-existing `sk-[A-Za-z0-9]{10,}` pattern —
  masking noise is strictly better than printing it, but the pattern stays
  over-broad (tracked, not changed here).
* **The nightly cron did not run any of this** (found 2026-09-18, same card).
  `secret-sweep` (manager profile, `30 3 * * *`, `no_agent`) executes
  `~/.hermes/profiles/manager/scripts/secret_sweep.sh`, which was a *pre-CRED-H3*
  copy: no literal gate, no flock, no per-repo cap, no deadline, no redaction —
  while `~/.hermes/scripts/scan_all_repos_for_secrets.sh` was byte-identical to
  the pre-CRED-H3 repo revision too. Both deployed copies are now the versioned
  scanner (byte-identical, checked) with the previous file kept as
  `*.bak-<timestamp>`; the Signal/`--notify` semantics are unchanged (same
  endpoint) plus one new INCOMPLETE alert.
* Existing `hooktest`/`realgate` still assert the *gate* redaction; the same
  leak-shape inside the pre-existing **hook** class scan is tracked separately by
  card `t_0d27779f` (CRED-H3b) — the scanner fix here is presentation-layer only.
* Runtime, pre-fix, measured live: the nightly scan ran **>2h25m without finishing
  and wrote no report at all** (no lock, no per-repo cap, no progress output), so a
  second nightly run could stack on top of it. Now: single-instance `flock`, a
  180s cap per repo per call, `grep -I` for PASS 1, discovery that prunes
  `node_modules`/`.cache`/`snap`/…, per-repo progress lines, and a whole-run
  `SCAN_DEADLINE` after which the report is still written and marked INCOMPLETE
  with exit 1. Measured: `hermes-orchestration` PASS 1 31.6s → 10.5s; discovery
  walk over 458 repos ≈40s (host load ≈16).
