# 58-disk-meter

Measures real disk footprints for **disk-aware placement** (Phase V6.0).

- `disk_meter.py` — pure functions (tested) + CLI: `--once`, `--report`,
  `--suggest`. Records filesystem `samples` and per-run `run_disk` deltas into
  `~/.hermes/state/disk.db`.
- The **per-run delta** is written by `fleet_scheduler.py` (statvfs before/after
  each dispatched task) — that is the placement signal.
- The **timer** samples the filesystem every minute (the curve).
- `--suggest` derives a per-node `disk_reserve_gb` (p90 of positive deltas ×
  margin, floored) for `fleet.json` caps — reserves are **set from this data**,
  not guessed.

Deployed by `playbook.yml` / `playbook-fleet-health.yml`.
