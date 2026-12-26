# 68-laptop-power

Keeps fleet **laptops** awake with the lid closed (Phase R, config-as-code).
Guarded by the `fleet_laptop` host flag (data, ADR-012): on non-laptops every
task no-ops, so the role can live in the uniform `playbook-node.yml`.

## What it configures

| Layer | File | Effect |
|-------|------|--------|
| systemd-logind | `/etc/systemd/logind.conf.d/99-hermes-lid.conf` | `HandleLidSwitch*` = `ignore`, `IdleAction=ignore` — boot / headless / pre-login |
| GNOME dconf (system-db) | `/etc/dconf/db/local.d/00-hermes-lid` + `/etc/dconf/profile/user` | `lid-close-*-action` and `sleep-inactive-*-type` = `nothing` — wins on a logged-in desktop |

Both layers are needed: while a GUI session is active, GNOME's `gsd-power` holds
the logind lid-switch inhibitor, so the logind setting alone is not enough on a
desktop machine.

## Enabling it on a laptop

1. `inventory.ini`: append `fleet_laptop=true` to the host's line.
2. `state/fleet/nodes.json`: add `"laptop": true` to the node.
3. `scripts/deploy.sh playbook-node.yml --limit <laptop>`

New laptops provisioned via `playbook-pxe.yml` also get the logind drop-in baked
into the autoinstall (defense-in-depth); the dconf layer is applied at onboarding.

## Caveat

The logind drop-in is applied by restarting `systemd-logind` (handler). With
`KillUserProcesses=no` (default) this does not kill sessions, but apply it when
the operator can tolerate a brief logind restart.

## Verify

```bash
systemd-analyze cat-config systemd/logind.conf | grep -E 'HandleLidSwitch|IdleAction'
gsettings get org.gnome.settings-daemon.plugins.power lid-close-ac-action   # 'nothing'
```
Then close the lid: the node stays SSH-reachable and `journalctl` shows no suspend.
