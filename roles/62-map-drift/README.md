# 62-map-drift

Runs `classify_public_boards.py` (to a scratch evidence dir, so it never clobbers
the allowlist at `bot/fleet_map/public_boards.json`) then `map_drift.py --notify`
on a daily timer. The report is posted to the Buzz **operator-decisions** channel
and, if `map_drift_signal_target` is set, a Signal nudge referencing Buzz.

Advisory only — it proposes allowlist additions/removals and flags `local_only`
mis-marks; it never edits policy. Run it on a node with `gh` + `~/repos`
(e.g. node-a). Wiring: `playbook-fleet-health.yml`.
