# openwrt/sdk anonymous-VOLUME leak — guard, lint, and test

**One line:** `openwrt/sdk:<target>-<version>` declares `/builder` as a docker
`VOLUME`, so **every `docker run` allocates a fresh ~1.5 GB anonymous volume that
`docker rm -f` never reclaims** — only `--rm` at run time, or `docker rm -v`, does.

Measured 2026-09-20 on CobradorWave (disk pass `t_69a82434`): one card —
net4sats-mvp-v2 `t_37878e39` — ran the SDK six times (a timed-out run plus
retries) and left **six dangling volumes = 8.895 GB**, i.e. 60 % of that box's
+14.7 GB regrowth that morning. The recipe it copied is this fleet's own
`skills/devops/openwrt-feed-development/scripts/apk-feed-rehearsal.sh`
(`docker run -d --name $CT … sleep infinity` + `docker rm -f $CT`) — since fixed.

The leak is invisible to the usual triage: `docker ps -a` is clean, the volumes
are *young* (so no age heuristic flags them) and they are only visible in
`docker volume ls -f dangling=true`.

## The rule

Detached SDK containers (`docker exec` / `docker cp` workflows):

```bash
docker run -d --rm --name "$CT" "$IMAGE" sleep infinity
trap 'docker rm -f -v "$CT" >/dev/null 2>&1 || true' EXIT   # covers EVERY exit path
```

- `--rm` is what reclaims the anonymous volume — **not** the teardown command.
- `docker rm -f -v` is belt-and-braces (harmless with `--rm`), and it is
  mandatory for any container that was somehow started *without* `--rm`.
- The teardown belongs in `trap … EXIT`/`ERR`, because the path that leaked was
  the **timeout/abort** path — a `docker rm -f` on the success path only does
  not help when the run is killed at the 300 s/1 h mark.
- Never `docker run --rm` **and** `docker cp` after the container exits: copy
  out *while it runs*, then stop it.

Scripted builds should assert the outcome, not trust the flags (see below).

## Tools

| file | what it does |
|---|---|
| `lib-sdk-volume-guard.sh` | sourceable bash: `sdk_volume_snapshot`, `sdk_new_dangling_volumes <baseline>`, `sdk_assert_no_new_dangling_volumes <baseline> <label>`, `sdk_start_detached <name> <image>`, `sdk_stop <name>`, `sdk_run_with_timeout <secs> <name> <image> <cmd>`. `sdk_run_with_timeout` is the whole fix in one call: `-d --rm`, hard timeout, teardown, then assert (exit 3 if the run leaked). |
| `assert-no-dangling-sdk-volumes.sh` | post-build guard. `--baseline FILE` fails only on volumes **new since the snapshot**; `--json` for machines. Exit 0 clean / 1 leaked / 2 usage. |
| `lint-sdk-docker-run.sh` | static guard for the *source*: flags `docker run -d` without `--rm` (R1) and `docker rm` without `-v` in a file that runs detached (R2). Joins `\`-continuations, skips comments, honours `# sdk-volume-lint: ignore[-file]`. Test suites that must EMBED the leaking pattern to reproduce it (this repo's `test-sdk-volume-leak.sh`, the feed repo's `test-sdk-volume-lifecycle-docker.sh`) carry `# sdk-volume-lint: ignore-file`, so a tree-wide sweep stays clean while the negative test stays honest. |
| `test-sdk-volume-leak.sh` | TDD suite: reproduces the leak for real, proves the guard catches it, proves the happy + timeout paths leak nothing, and lints the repo's own shell scripts. |

```bash
# after any SDK build
scripts/ops/openwrt-sdk/assert-no-dangling-sdk-volumes.sh --baseline "$BASE"

# before committing a build helper
scripts/ops/openwrt-sdk/lint-sdk-docker-run.sh path/to/helper.sh

# full proof (needs docker + one local openwrt/sdk image)
scripts/ops/openwrt-sdk/test-sdk-volume-leak.sh --image openwrt/sdk:mediatek-filogic-v25.12.5
```

## Detection + reaping an existing leak

```bash
docker volume ls -f dangling=true -q                    # candidates
docker system df -v | awk '$0 ~ /VOLUME NAME/ {f=1;next} f && $3=="0"'   # LINKS=0
docker volume inspect <name> --format '{{json .Labels}}' # {"com.docker.volume.anonymous":""}
# prove it is scratch before deleting: read-only probe of the contents
docker run --rm -v <name>:/probe:ro alpine ls /probe     # staging_dir/ build_dir/ feeds/ = build tree
docker volume rm <name>
```

Only delete when the volume is dangling **and** its contents are a build tree
(no database, no credentials, no deliverable). Gate the delete on
`docker volume ls -f dangling=true -q | grep -qx <name>` at removal time — the
`disk-cleanup` skill's step 3 rule.

## Verification evidence (2026-09-20, this box)

`test-sdk-volume-leak.sh --image openwrt/sdk:mediatek-filogic-v25.12.5` →
**10 pass / 0 fail**, including:

- T3 reproduces the bug live: `docker run -d` + `docker rm -f` left
  1 dangling anonymous volume (label `com.docker.volume.anonymous`), and the
  guard exited 1 naming it and the fix.
- T4 guard silent again after `docker volume rm`.
- T5 happy path via `sdk_run_with_timeout`: container reaped, **0 new dangling volumes**.
- T6 **timeout path** (rc=124 at a 5 s cap while the container kept writing to
  `/builder`): **0 new dangling volumes** — the exact regression this card exists
  for.
- T7 every shell script under this repo's `scripts/` + `state/` is lint-clean.

Whole-host check afterwards: `docker volume ls -f dangling=true -q` empty.

## Where this came from

- Disk pass: card `t_69a82434`, report
  `example-user/hermes-orchestration` → `scripts/ops/disk-cleanup/2026-09-20-disk-cleanup.md`
  §3.1 (evidence) and §6.1 (follow-up).
- Fix card: `t_6cc04613` (this branch, `ops/openwrt-sdk-volume-leak`).
- Skills updated in the same change: `disk-cleanup` (pitfall),
  `openwrt-feed-development` (pitfall + fixed `scripts/apk-feed-rehearsal.sh`
  and the two recipe references that carried the detached pattern).
