# 86-cron-stagger

Reconciles scheduled-job **start times** so a small node stops forking every
periodic job in the same second.

## Why

The fleet's load incidents are not one hog. On CobradorWave (4 cores / 7 GiB,
2026-10-10 18:56, 4 workers running) the measured shape was:

| signal | before |
|---|---|
| `load average` | 25.4 / 27.7 / 30.5 (peak 37.9) on 4 cores |
| `/proc/pressure/io` | `some avg10=58.9`, **`full avg10=21.4`** |
| `vmstat` | `wa` 25-84 %, `bi` up to 44k blocks/s |
| swap | 7.8 GiB of 19 GiB used |
| concurrent `hermes` processes | 67 |

~28 crontab entries shared `*/5`, `*/10`, `*/15`, `*/30` and `0 * * * *`.
Crontab has no jitter primitive, so they all forked on the same second; the
resulting wake storm is what thrashes swap and stalls on IO.

## How

`cron_staggerize.py` projects the live crontab so each hourly-or-faster periodic
entry runs through `stagger.sh`:

```
*/5 * * * * /home/x/.hermes/scripts/stagger.sh --name <id> --window 150 -- /original/cmd ...
```

* Only the **command** changes — the schedule fields are preserved verbatim.
* `window = min(period // 2, cron_stagger_max_jitter)` — half the period, so a
  job's cadence is unchanged; worst-case added latency is bounded.
* The offset is `sha256(identity)[:8] mod window`: deterministic, so a job keeps
  a stable phase across runs and restarts (no drift accumulation).
* Jobs with a period > 1 h are left alone; a daily one-shot fires alone and a
  delay would only move the work.
* `--name` is derived from the command, so re-ordering the crontab or editing a
  neighbour's minute does not move a job's phase.

## Idempotency and rollback

The projection is idempotent (`0 job(s) staggered` on a converged node, so
`changed=0`). The pristine crontab is written **once** to
`cron_stagger_snapshot` and never overwritten; roll back with:

```bash
crontab ~/.hermes/state/crontab.pre-stagger.txt
```

## Run

```bash
ansible-playbook -i inventory.ini playbook-cron-stagger.yml --limit node-a -c local
```

Focused playbook on purpose: `playbook-governance.yml` bundles `29-live-router`,
which **restarts `zai-proxy`** — a session whose own model calls go through
`localhost:9099` cannot safely bounce it (self-deadlock).

## Verification (read-back, not PLAY RECAP)

```bash
crontab -l | grep -c 'stagger.sh --name'      # > 0
scripts/fleet/cron_stagger_probe.py --seconds 400   # forks/s + pressure/io full avg10
```

## Pitfalls

* **Never wrap a long-running/daemon command.** The same invariant as
  `bulk-serial.sh`: a `Type=simple` unit that never exits must not pass through
  a wrapper. This role only projects *crontab* entries, which are all
  fire-and-forget, and `stagger.sh` `exec`s the command (it does not fork and
  wait), so the job's own lifetime is unchanged.
* **`crontab -l` can be empty or absent** (no crontab yet). The applier writes
  through `crontab "$tmp"` only when the projection actually differs, so a node
  with no crontab is left with none.
* **Two writers.** Any role that registers cron entries plus this projection both
  write the crontab. The projection reads the *live* crontab each run, so it
  re-staggers whatever the other roles left; run it last, and expect a
  re-converge (not a conflict) if another role's `cron:` task re-creates an
  unwrapped entry.
