# 86-mt6000-omr-canary

Periodic, read-only check of the MT6000 OMR Shadowsocks-2022 auth path.

## Why

The 2026-12-12 outage was a bare server PSK in `shadowsocks-rust.sss0` while
the VPS runs SIP022 multi-user. The VPS reset every tunnelled flow, but
`omr.proxy` still reported `up` because the tracker probes reachability, not
authentication. A manual apply fixes it; this timer notices a recurrence.

## What it does

Every 5 minutes, as the fleet user:

- reads the SS2022 password length and colon-part count (never prints it);
- checks `openmptcprouter.vps.get_config` is `0`;
- checks the local SOCKS listener returns `200`/`301`/`302`;
- checks the router egress is the OMR VPS.

It writes `{{ mt6000_omr_canary_status_file }}` for the fleet health component.
It is read-only; `--repair` is available for an operator but is not wired to
the timer.

## Opt-in

`mt6000_omr_canary_enabled` defaults to `false`. Only a host that can reach the
MT6000 private LAN and has the router key should enable it. `host_vars/node-f.yml`
is the current host.

## Verify

```bash
systemctl is-active hermes-mt6000-omr-canary.timer
systemctl status hermes-mt6000-omr-canary.service --no-pager
cat ~/.hermes/bot/mt6000_omr_auth_canary.json
```

## Rollback

```bash
ansible-playbook -i inventory.ini playbook-mt6000-omr-canary.yml --limit node-f \
  -e mt6000_omr_canary_enabled=false
systemctl disable --now hermes-mt6000-omr-canary.timer
```
