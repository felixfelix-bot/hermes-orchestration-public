# 85-fleet-egress-fallback

Keeps a Hermes node on the internet when the fleet's normal gateway is up as a
LAN switch but its WAN is dead.

## Why

The gateway can still hand out LAN addresses while carrying no internet. Every
node remains reachable on the LAN, so the failure is easy to miss: the fleet
loses provider access but SSH still works. The existing WiFi roles did not cover
this case on the networkd laptops:

- `71-wifi-uplink-guard` returns immediately when there is **no active WiFi**
  link, so a node whose WiFi is down never tries the known hotspot.
- Its guard and policy are NetworkManager-only; `node-f`, `node-e`, and `node-g` are
  netplan + systemd-networkd.
- `42-egress-health` ranks paths that already have an address; it does not bring
  WiFi up and does not repair DNS.

## What

- **Profile renderer**: writes the ordered fallback profile set
  (`fleet-7a`, `fleet`, `StarGate`, `Pixel_9040`) into the host's native netplan/NM
  config (root-only), using the existing
  `scripts/fleet/wifi_profiles_apply.py`. No `netplan apply`; the role runs
  `netplan generate` + renderer reload.
- **Watchdog**: `scripts/fleet/fleet_egress_fallback.py`, a root systemd timer.
  It probes internet **and DNS** on every candidate uplink without `ping`, and
  when no primary path works it tries the configured APs in order. The first AP
  that associates, gets DHCP, and passes the probe wins; failed candidates are
  skipped. It sets a low route metric, repairs per-link DNS, and probes again.
- **Failback**: when a separate primary interface (e.g. Ethernet) is healthy
  again, it restores metrics/DNS and leaves the fallback link idle. Same-radio
  failback is conservative; use `--failback` manually.
- **Self-gating**: disabled by default and a no-op without a `wl*` interface, so
  it is safe in `playbook-node.yml` for the whole fleet. VPS nodes and a
  wired-only `node-b` are skipped.

## Secrets

PSKs are never stored in git, the role, or the runtime config. Supply the
ordered profile set at run time:

```bash
export FLEET_WIFI_FALLBACK_PROFILES='[
  {"ssid":"fleet-7a","key_mgmt":"psk","psk":"..."},
  {"ssid":"fleet","key_mgmt":"psk","psk":"..."},
  {"ssid":"Pixel_9040","key_mgmt":"psk","psk":"..."}
]'
ansible-playbook ... playbook-fleet-egress-fallback.yml --tags bootstrap
unset FLEET_WIFI_FALLBACK_PROFILES
```

They are written only to the root-owned netplan/NM profiles. `no_log: true`
covers the render task.

## Deploy

From the repo root, after connecting the controller to the dead gateway LAN:

```bash
make egress-discover
make egress-canary HOST=node-f
make egress-apply
# join Pixel_9040, then:
make egress-verify
```

The wrapper reads `FLEET_WIFI_FALLBACK_PSK` or prompts privately. The raw
Ansible commands are below for debugging:

```bash
# one node, over the dead gateway's LAN
python3 scripts/fleet/fleet_lan_inventory.py --write /tmp/fleet-lan.ini
ansible-playbook -i inventory.ini -i /tmp/fleet-lan.ini \
  playbook-fleet-egress-fallback.yml \
  --limit node-f --tags bootstrap

# verify only (no PSK needed)
ansible-playbook -i inventory.ini -i /tmp/fleet-lan.ini \
  playbook-fleet-egress-fallback.yml \
  --limit node-f --tags verify \
  -e fleet_egress_fallback_manage_profile=false
```

The default `fleet_egress_fallback_activate=deferred` installs and starts the
timer but leaves a 120 s first-run delay. That lets a bootstrap play finish
before a node whose only management path is the same WiFi radio switches away.

Use `-e fleet_egress_fallback_activate=now` only when management is over a
separate interface (Ethernet).

## Verify

```bash
sudo /usr/local/sbin/fleet_egress_fallback.py --status --json
ip -4 route
resolvectl status
curl -4 -sS -o /dev/null -w '%{http_code}\n' https://1.1.1.1
systemctl status hermes-egress-fallback.timer
journalctl -u hermes-egress-fallback.service -n 50 --no-pager
```

## Rollback

```bash
ansible-playbook ... --tags rollback \
  -e fleet_egress_fallback_state=absent
# or on the node:
sudo /usr/local/sbin/fleet_egress_fallback.py --deactivate
sudo systemctl disable --now hermes-egress-fallback.timer
```

The WiFi profile is left in place by default; the netplan write keeps a
`.bak-wifi-profiles` copy.

## Known limits

- A hotspot that isolates clients prevents controller→node SSH on that AP. Keep
  the dead-gateway LAN (preferably Ethernet) as the management path, or use the
  FIPS mesh via the public VPS peers.
- Only `fleet-7a`, `fleet`, `StarGate`, and `Pixel_9040` should be in the allowlist;
  the other visible SSIDs are either on the broken LAN gateway or open hotspots.
- A node whose only uplink is the dead WiFi cannot keep both networks. It will
  leave the dead LAN when it switches; verify after the operator joins the
  fallback AP.
- Pixel hotspots may be WPA2/WPA3; the default `psk` works for WPA2. If
  association fails, set `fleet_egress_fallback_key_mgmt=sae` and re-render.
