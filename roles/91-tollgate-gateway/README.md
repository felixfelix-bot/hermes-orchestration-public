# 91-tollgate-gateway

Controller-side Ansible role that converges the Hermes GL-MT3000 (`tollgate-76AA`)
as a TollGate MPTCP gateway from a **pinned `tollgate-module-basic-go` artifact**.

## Boundary

- `tollgate-module-basic-go` owns the generic mechanism: `mptcp_bonding` schema
  fields, kernel endpoints/policy routing, built-in Shadowsocks-over-MPTCP
  proxy, NDS-aware TPROXY steering, `stealth_mode`, admin/CLI surfaces.
- This role owns only site policy/deployment: which artifact commit/sha is
  pinned, which router uplinks exist, which OpenBao secret names hold the
  credentials, the GL-MT3000's LAN/steering CIDRs and when stealth mode is on.

No SSID, PSK, bond password or server credential is stored in this repo. The
desired spec rendered by the role carries only `{secret: <name>, field: <field>}`
references; `scripts/fleet/tollgate_gateway_apply.py` resolves them from the T14
trust-root OpenBao at apply time, keeping values in memory and piping them to
the router over SSH stdin.

## Inputs

- `tollgate_gateway_commit` + `tollgate_gateway_artifact_sha256`: pinned
  `tollgate-wrt` artifact built from the tested `tollgate-module-basic-go`
  commit with its pinned OpenWrt SDK.
- `tollgate_gateway_artifact_path`: local artifact path on the controller
  (default `~/.hermes/artifacts/tollgate-76aa/...`).
- `tollgate_gateway_omr_secret` / `tollgate_gateway_wifi_secret`: OpenBao secret
  names (`secret/fleet/<name>`); credential field names are role defaults.
- `tollgate_gateway_mptcp_*`, `tollgate_gateway_stealth_mode`,
  `tollgate_gateway_uci`: site schema/UCI values in `group_vars/tollgate_gateway.yml`.

## Usage

```sh
ansible-playbook -i inventory.ini playbook-tollgate-gateway.yml
# check mode (no writes)
ansible-playbook -i inventory.ini playbook-tollgate-gateway.yml --check
```

The apply script:

1. verifies the artifact sha256 and skips reinstall when the router already
   reports the pinned commit, otherwise installs via `apk add --allow-untrusted`;
2. converges the desired UCI options (wireless uplink SSID/PSK from OpenBao,
   guest/private APs, WAN/WWAN metrics, NDS gateway bridge) with
   compare-and-converge and commits only changed configs;
3. merges managed keys into `/etc/tollgate/config.json` via
   `tollgate config save` (the schema-backed contract), preserving wallet/mint
   and other unmanaged keys, then restarts `tollgate-wrt`;
4. runs `tollgate config apply` and verifies MPTCP limits/endpoints, steering
   chain, SOCKS/TPROXY listeners, stealth-mode hidden flags (guest hidden,
   private visible) and SOCKS egress through the bond peer.

Toggling stealth mode through Ansible is a `tollgate_gateway_stealth_mode:
true|false` change followed by the playbook; the admin board exposes the same
schema field (`stealth_mode`) for interactive toggling.

## Rollback

Config backups live on the router under `/etc/tollgate/config_backups` and the
router's OpenWrt backup (`sysupgrade -b`) is the restore path; the apply script
is idempotent and a failed run reports its verification error without claiming
success. Existing per-host `90-mptcp-client` / `86-mt6000-gateway` remain the
reference/transitional implementation until this role's dogfood passes.

## Opt-in mining / ehash (Phase 6)

The generic `mining` schema block is supported by the role but **disabled by
default** (`tollgate_gateway_mining_manage: false`) because the currently pinned
router artifact (`f1a68d17`) predates it. To opt in:

1. Pin an artifact built from a `tollgate-module-basic-go` commit containing
   the `mining` package/schema (for example the `feat/mining-ehash` PR).
2. Set `tollgate_gateway_mining_manage: true` and the generic values
   (`tollgate_gateway_mining_enabled`, `backend`, `listen_port`,
   `upstream_pool`, `pool_worker`, `stratum_v1`, `stratum_v2`) in site vars.
3. Put the pool password in the trust root / OpenBao (for example
   `secret/fleet/tollgate-76aa-mining` field `pool_password`) and name it in
   `tollgate_gateway_mining_pool_password_secret` — never in this repo or
   `config get` output.

The apply script resolves the secret only at apply time and the schema-backed
`config save` keeps the router's write-only value. Verification checks
`mining.enabled` matches and, when `stratum_v1.allow_preauth_stratum` is true,
that the narrow `allow tcp port <listen_port>` entry is present in NDS's
`users_to_router`. Leave manage=false until a mining-capable artifact is pinned
so the desired config is not written against an older schema.
