# 86-egress-dns-pin

Pins public DNS to the interface that holds the default route.

## Problem

A gateway change can move the default route to a NIC that has an address and a
route but **no resolver**. systemd-resolved is then left with only the FIPS
`~fips` route (`fips-dns.service`), so ordinary names do not resolve. Every
provider lane fails at ~1 ms, the egress probe says "all paths failed", and the
flat router reports `egress degraded (all providers unreachable)` even though
raw-IP egress works.

Separately, USB-CDC NICs report `operstate: UNKNOWN`, which made
`egress_health.discover_interfaces()` skip the only interface with a default
route.

## What this role does

Installs `scripts/fleet/egress_dns_pin.py` plus a root systemd timer. Every
minute the script:

1. picks the lowest-metric default route;
2. is a **repair-only no-op** when the probe host already resolves — working
   DHCP/split-DNS nodes are never normalized;
3. otherwise builds `[gateway, 1.1.1.1]` (gateway first when
   `include_gateway`), applies `resolvectl dns/domain/default-route`, **keeps
   the link's existing search/routing domains** (`lan`, `Realtek`, `~corp`) and
   appends `~.`, flushes caches, and reverts the previous link if the uplink
   moved.

It never touches the global `~fips → [::1]:5354` drop-in.

**Rollout:** opt-in. `fleet_egress_dns_pin_enabled` defaults to `false`; only
node-f is enabled until the role has been canaried on a second node class.
Canary one host with `-e fleet_egress_dns_pin_enabled=true`, verify the
read-back, then either keep it in host_vars or remove it with
`-e fleet_egress_dns_pin_state=absent`.

## Variables

See `defaults/main.yml`. The important ones:

| Variable | Default | Meaning |
|---|---|---|
| `fleet_egress_dns_pin_enabled` | `false` | master switch (opt-in per host) |
| `fleet_egress_dns_servers` | `["1.1.1.1"]` | extra resolvers |
| `fleet_egress_dns_include_gateway` | `true` | put the default gateway first |
| `fleet_egress_dns_probe_host` | `api.deepseek.com` | resolution check |
| `fleet_egress_dns_interval_s` | `60` | timer cadence |

## Verification (read back from the node)

```bash
systemctl is-active hermes-egress-dns.timer
systemctl is-active hermes-egress-dns-canary.timer
resolvectl dns | grep -A1 <iface>
resolvectl domain | grep -A1 <iface>
resolvectl query node-f.fips          # must still answer
getent hosts api.deepseek.com
python3 /usr/local/sbin/egress_dns_pin.py --json --config /etc/hermes/egress-dns.json
/usr/bin/python3 /usr/local/sbin/egress_dns_canary.py --json
```

The canary is read-only: it runs the pin with `--dry-run` and fails when the
timer is inactive, the last pin run failed, the probe host does not resolve, or
the pin reports an unapplied repair. It writes
`/run/hermes-egress-dns-canary.json` for monitoring.

## Operator laptop (T14)

T14 is an egress-only `[fips_peers]` host; the fleet must not reach it. Install
the pin locally, as root (the local connection plugin's become prompt is
unreliable on this host):

```bash
sudo ansible-playbook /home/fleet/worktrees/mt6000-default/playbook-egress-dns-pin-local.yml
```

This uses `connection: local` and does not add T14 to `[hermes]`.

## Rollback

IaC (preferred):

```bash
ansible-playbook ... \
  -e fleet_egress_dns_pin_enabled=true \
  -e fleet_egress_dns_pin_state=absent
```

Manual:

```bash
systemctl disable --now hermes-egress-dns.timer
resolvectl revert <iface>
```

## Not in scope

This is not a DNS cache. systemd-resolved already caches per node. A shared
forwarder (e.g. on the VPS pair, addressed over FIPS) is a separate, optional
fallback and must never be the only upstream.
