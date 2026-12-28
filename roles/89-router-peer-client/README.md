# Role `89-router-peer-client`

Point a **non-fleet private-FIPS peer** (the operator's T14) at the fleet's
**token-authed market router share** so its opencode/agents get market-based
routing (cheapest-healthy-first, try-next-cheapest failover) without holding
duplicate upstream provider keys and without joining the fleet.

```
T14 opencode ── http://127.0.0.1:9099 ──▶ cw-router-tunnel.service (ssh -L)
                                    └─▶ <router_user>@<router_host>:9098
                                         └─ lan-share-sidecar (token gate, role 83)
                                            └─ 127.0.0.1:9099 flat_router (market)
```

## Why a separate role (not `84-router-lan-client`)

Role 84 is the **fleet** client: it strips upstream provider keys, writes the
home + manager/profile `.env`, and disarms the failover watcher. Those semantics
belong on an interchangeable fleet node, not on the operator's personal peer.
Role 89 does the peer-relevant subset and leaves the hermes agent untouched.

## Egress-only (one-way trust)

The peer **dials out**; the tunnel binds loopback; the fleet never reaches the
peer. The peer is **not** in `[hermes]`/`[fleet]`/`[opencode_nodes]` and runs no
other fleet roles. It holds **only** the share token.

## Usage

```bash
# on the peer, connection=local
ansible-playbook -i inventory.ini playbook-router-peer-open.yml --limit t14
```

Inventory (egress-only group):

```ini
[router_peers]
t14 ansible_connection=local home_dir=/home/fleet router_peer_enabled=true \
    router_peer_router_host=node-a.fips router_peer_ssh_key=~/.ssh/id_rsa
```

## Key variables

| Var | Default | Meaning |
|---|---|---|
| `router_peer_router_host` | `node-a.fips` | router host on the FIPS mesh (must be resolvable; **not** an ssh alias) |
| `router_peer_router_hosts` | `[<host>]` | ordered fallback list |
| `router_peer_router_user` | `fleet` | ssh user on the router host |
| `router_peer_ssh_key` | `~/.ssh/id_rsa` | mesh key (also carries the token fetch) |
| `router_peer_local_port` | `9099` | local tunnel endpoint clients dial |
| `router_peer_remote_port` | `9098` | the token sidecar (never raw `:9099`) |
| `router_peer_secret_file` | `~/.config/opencode/secrets/router_share.key` | `{file:}` target (0600) |

## Token rotation

Server side: `rm ~/.hermes/bot/lan_share_token` on the router host and re-run
`playbook-router-lan-share.yml --limit <router>`; then re-run this role to
re-fetch. The sidecar reloads the token on file change (no restart).

## Related

- `roles/83-router-lan-share` — the server side (token-authed sidecar).
- `docs/PLAN-t14-opencode-router-peer.md` — full plan + checklist + live
  verification evidence.
