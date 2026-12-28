# 91-mt6000-fips

Manages the MT6000's **device-local** FIPS daemon and `fips.yaml` from IaC.

## Why

FIPS 0.5.3 grows to ~600 MB on this mesh and OOMs the 1 GB MT6000. The router
must not run a full routing/gateway node. The fleet policy is:

- **leaf-only** (`node.leaf_only: true`, no forwarding/tree participation)
- **no TUN/DNS/LAN rendezvous/gateway**
- conservative `node.limits` (32 sessions, 4 peers, 8 links)
- longer `node.rekey` (600 s / 1,000,000 messages)
- service **stopped/disabled** by default

The template keeps `node.identity.persistent: true` and never writes an nsec;
the device's key file is preserved.

## Safety

- `mt6000_fips_apply: false` by default. The playbook is read-only.
- Service state and config are gated separately
  (`mt6000_fips_apply_service`, `mt6000_fips_apply_config`).
- A config apply is **refused** when `mt6000_fips_peers` is empty or when the
  live `fips.yaml` carries an inline nsec (requires an explicit identity
  migration).
- Every apply backs up the live `fips.yaml` first.

## Usage

```bash
# read-only preflight (prints the redacted live config + service/memory)
ansible-playbook -i inventory.ini playbook-mt6000-fips.yml

# stop/disable the daemon (the safe 1 GB action)
ansible-playbook -i inventory.ini playbook-mt6000-fips.yml \
  -e mt6000_fips_apply=true -e mt6000_fips_enabled=false

# leaf-only config + service enabled (after peers are captured)
ansible-playbook -i inventory.ini playbook-mt6000-fips.yml \
  -e mt6000_fips_apply=true -e mt6000_fips_enabled=true
```

The router is OpenWrt (no Python); the role uses `raw` and a base64 write.

## Tests

`tests/fleet/test_mt6000_fips.py` renders the template (pytest) and asserts
leaf-only, limits, rekey, peers, empty-peer rendering, and no nsec. CI also
runs `ansible-playbook --syntax-check` for the playbook.

The live apply is an operator gate: it must be run against the MT6000 and the
post-state read back from the device (`ps`, `/etc/rc.d/S*fips`, `free -m`).
