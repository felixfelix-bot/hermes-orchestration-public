# 71-wifi-uplink-guard (t_e7c5d5534f00)

Keeps a roaming laptop on a network that actually delivers internet.

> **Scope note:** role 85 (`85-fleet-egress-fallback`) owns the
> failure-triggered fallback to the operator hotspot (`Pixel_9040`). It handles
> the case where WiFi is entirely down and the networkd laptops. This role
> remains the owner of trusted-SSID policy and shared profile replication; do
> not enable both watchdogs on the same host (`[wifi_fallback]` sets
> `wifi_uplink_guard_enabled: false`).

## Why
The node-a laptop auto-joined open/OWE hotspots (`TollGate-*`, `tg-*`,
`berlin.freifunk.net`, captive portals) that carry no internet. NetworkManager
picks the highest-priority autoconnect profile, but every profile had
`autoconnect-priority 0` and the trusted profile was even `autoconnect=no`, so
once NM landed on a dead open AP it never failed back — hermes went offline and
only a manual switch recovered it.

## What
* **Policy** (`scripts/fleet/wifi_netplan_policy.py`): trusted SSIDs get
  `autoconnect=yes, priority=100`; open hotspots get `priority=-100`. Applied to
  NetworkManager *and* persisted into the backing `/etc/netplan/90-NM-*.yaml`
  passthrough, then `netplan generate` + `nmcli connection reload` (never
  `netplan apply`, which can bounce the live link).
* **Watchdog** (`scripts/fleet/wifi_uplink_guard.py`, systemd user timer every
  90 s): probes real internet (TLS to the provider set), and if offline while a
  trusted SSID is visible, brings it up and re-probes. Edge-triggered: it only
  alerts on a state change, so it cannot spam.
* **Replication** (`scripts/fleet/wifi_profiles_apply.py`): delivers the secured
  profile+PSK set to the other laptops from OpenBao, rendered to netplan with
  deterministic UUIDs. Seed once with `wifi_profiles_export.py` (see below).

## Opt-in (inventory)
```
node-a        wifi_uplink_guard_enabled=true wifi_sync_shared_profiles=true
node-e/node-f/node-g  wifi_sync_shared_profiles=true
```

## Deploy
```
scripts/deploy.sh playbook-wifi-uplink-guard.yml --limit node-a
scripts/deploy.sh playbook-wifi-uplink-guard.yml --limit node-e,node-f,node-g
```

## Seed the shared profile set (once)
```
sudo python3 ~/.hermes/scripts/wifi_profiles_export.py \
  | bao kv put secret/fleet/wifi-profiles profiles=@-
```

## Verify
```
~/.hermes/scripts/wifi_netplan_policy.py --json          # dry run
~/.hermes/scripts/wifi_uplink_guard.py --json            # current verdict
systemctl --user status wifi-uplink-guard.timer
```

## Back up + publish the shared set (once)
```
# on the controller (root reads the netplan source); writes the sops backup and
# (with a token) puts secret/fleet/wifi-profiles:
sudo python3 ~/.hermes/scripts/seed_wifi_profiles.py --repo ~/hermes-orchestration --openbao
```
The sops backup is `state/sops/wifi-profiles.enc.yaml`; the runtime copy is
`secret/fleet/wifi-profiles`. Cobrador's netplan remains the export source.
