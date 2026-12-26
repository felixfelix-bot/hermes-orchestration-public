# Fleet nostr-git (ngit) Policy

> **One place** that says how this fleet treats nostr (`ngit`) git remotes.
> Related decisions: [D-111](../DECISIONS.md) (hermes-orchestration mirror drop),
> [D-112](../DECISIONS.md) (fleet sweep — market/microfips). Decision date:
> **2026-08-15** (human-gate t_7707a9de), executed 2026-08-16.

## Policy

1. **GitHub is canonical.** Every fleet repo's primary remote is GitHub.
   Nostr mirrors are **dropped as of 2026-08-15** — no repo treats a
   `nostr://` remote as its source of truth.
2. **No new ngit init, no identity rotation.** Explicitly rejected in the
   gate decision (irreversible: publishes a public coordinate under an
   identity). Do not run `ngit init` or rotate nostr keys as part of git ops.
3. **Dead nostr remotes are removed, content first.** Before removing a
   nostr remote: fetch it if still readable, diff against local + GitHub
   refs, and preserve any nostr-only commits on a local branch
   `archive/nostr-diverged-<date>`. Then delete the remote and the dead
   `nostr.repo` (naddr) config binding.
4. **Revival path** (any repo): obtain the maintainer nsec for the repo's
   nostr coordinate → re-add the remote
   (`nostr://<npub>/relay.ngit.dev/<repo>`) → resolve divergence vs the
   archive branch (merge or cherry-pick nostr-only commits) → push.

## Per-repo disposition (2026-08-16)

| Repo | nostr coordinate | nostr-only content | Action taken |
|---|---|---|---|
| hermes-orchestration | npub1xh6njjx (maintainer key absent) | 41 commits → `archive/nostr-diverged-20260815` @ cdaeec4e | D-111: remotes removed from both clones, GitHub=origin |
| ~/hermes-orchestration (duplicate clone) | npub1xh6njjx + npub12m5exm | (covered above) | Verified LIVE (state-sync systemd + secret-scan cron run from it); nostr remotes + dead `[nostr]` config section removed; synced to GitHub parity 0971d7e — **kept, not deleted** |
| market (worktree of ~/market) | npub1yx4gwdd (maintainer nsec **on host**) | 12 commits on `fix/e2e-reliability-focused` → `archive/nostr-diverged-20260815` @ f0c4f111 | Remote unreadable (both default git servers fail, authenticated or not) → remote + dead naddr removed; **nsec/npub kept in config for revival** |
| microfips | npub1xh6njjx (same absent maintainer as orchestration) | **zero** — all 17 nostr tips ancestors of local branches | Remotes `origin` + `ngit` removed, stale `refs/remotes/ngit/*` pruned, `nostr.repo` unset; GitHub `fork` remains sole remote |

Caveat (market): divergence was measured against the last successful fetch
cache; the remote currently serves no refs at all, so nothing newer could
have been missed on the wire.

## Long tail (CLOSED 2026-08-16)

The 2026-08-16 config scan inventoried **71 configs** with `nostr://` URLs:
**65 swept**, **6 kept by nature**. A final rescan surfaced one straggler
(`~/repos/bitblik-trustproof-demo-lean` — relay remote at parity with the
local snapshot, zero nostr-only commits), swept the same day: **66 swept
total**.

Per swept repo: relay probed/fetched where readable → nostr-only tips
archived → nostr remotes + `nostr.repo` (naddr) binding removed →
`nostr.nsec`/`nostr.npub` **kept** (revival path) → non-nostr remotes
untouched. 24 distinct nostr-only tips across 15 repos preserved under
`archive/nostr-diverged-20260816` (bare alias where a single tip; multi-tip
repos keep `archive/nostr-diverged-20260816/<remote>/<ref>` — a bare alias
cannot coexist with that namespace). Biggest preserves: tollgate-os
(+1290), repos/tollgate-module-basic-go (+1024), fips (+799), fips2
(+331), repos/bitblik (6 PR refs), tollgate-captive-portal-site (4 refs).

Kept by nature (nostr is their subject, remotes stay): `gitworkshop`
(gitnostr.com workshop), `gitworkshop-fixes` (ngit-relay fix tooling),
`nak-dms`, `ngit-demo-repo`, `nostr-server-setup`, `test-repo` (ngit
install testbed).

Acceptance: fleet-wide rescan 2026-08-16 → exactly those 6 configs still
reference `nostr://`; all others clean. Evidence artifacts (inventory,
plan, sweep log, per-repo config backups, verification report) live in
kanban t_c7e070b8 workspace on the admin board.

## Out of scope / rejected

- `ngit init` on any repo (new nostr publication).
- Nostr key rotation (`ngit account` changes).
- Deleting maintainer nsec material found in configs — it is the revival
  path and stays where ngit stored it.
