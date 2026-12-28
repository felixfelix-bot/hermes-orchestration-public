# 91-fleet-relay

Gives a fleet node its **own nostr relay**, reachable **only** over the private
FIPS mesh, at the node's own identity:

```
ws://<node-npub>.fips:80
```

Part of the fleet nostr control plane
(`plans/PLAN-fleet-nostr-control-plane.md`, phase **P1**). The relay is what a
peer (`nak req`), the operator's client, and the per-node fleet agent (P2) all
talk to. Nothing here touches the clearnet (D1 = laptop-only).

## Adopted pattern — and the delta (read this first)

The building block is upstream `jmcorgan/fips`
[`examples/sidecar-nostr-relay`](https://github.com/jmcorgan/fips): *strfry
behind nginx, mesh-only reachability, app isolated from host IPv4*. We adopt the
**pattern**, not the whole example.

**Option A (manager decision, 2026-10-13).** The upstream example starts its own
FIPS daemon in its own netns (host ports `2121/udp` + `8443/tcp`) and mints a
**new** `ws://<sidecar-npub>.fips:80`. On a fleet node those ports are already
the node's own mesh daemon (`03-fips-mesh`), and a new sidecar npub is in no
peer's `peers.allow` roster — so no existing peer could reach it and the `.fips`
name would not resolve. Every consumer of this relay (P1's own gate-6 verify,
P2, P3, P5) addresses the **node's existing npub**.

So: the relay rides the node's **existing** mesh and key. `fips.yaml` is owned
by `03-fips-mesh` and is deliberately **not** re-templated here; no second FIPS
identity is created.

### Isolation delta vs the upstream netns lock

| | upstream sidecar | this role (Option A) |
|---|---|---|
| netns | app container in the sidecar's private netns | none — there is no second FIPS to own a netns |
| app container | `network_mode: service:fips` | n/a (native systemd units) |
| strfry exposure | netns + iptables | strfry binds `127.0.0.1` only |
| mesh edge | sidecar `fips` stack | nginx binds **only** the node's `fips0` address |
| ingress filter | per-netns iptables | `fips-firewall` drop-in (`/etc/fips/fips.d`) |

The upstream **netns lock is weaker here** and that is accepted: mesh
reachability is already gated by FIPS mesh authentication + the strict peer ACL
(`03-fips-mesh`), and strfry is a single hardened binary that never gets a
public bind. The compensating controls are (a) strfry is loopback-only, (b)
nginx has exactly one `listen` directive, on the `fips0` address, and (c) the
stock nginx default site (IPv4 wildcard `:80`) is removed — so there is no
listener on any non-mesh interface to filter, only the mesh accept to allow.

**Why not the container at all:** a container in its own netns cannot receive
traffic addressed to the host's `fips0` overlay address; using `network_mode:
host` to make it work dissolves the netns isolation the container exists to
provide. Native systemd units are the honest implementation of the same
invariants (role `53-buzz-relay` precedent for strfry on this fleet).

## Requirements

- the node already runs the fleet mesh (`03-fips-mesh`): `/etc/fips/fips.pub`
  exists and `fips0` carries a global IPv6 address,
- the docker daemon is **not** required or used,
- port `{{ relay_http_port }}` (80) free on the node,
- to build the engine: the apt deps in `relay_strfry_build_deps` (git, g++,
  make, perl, libssl/zlib/lmdb/flatbuffers/secp256k1/zstd dev), a few hundred MB
  of disk and a few minutes of CPU. No Rust toolchain.

### Engine install (why it compiles)

strfry publishes **no GitHub release binaries** — its `/releases` list is empty
(only git tags), so `get_url` on a release asset returns 404. `53-buzz-relay`
still carries that dead URL
(`.../strfry/releases/download/0.9.6/strfry-linux-amd64` → HTTP 404). This role
therefore builds strfry from source at a pinned tag using upstream's documented
Debian/Ubuntu recipe, guarded by a versioned stamp file so a re-converge is a
no-op. Bump `relay_strfry_version` to rebuild.

## Data (source of truth)

Nothing is hand-edited on the host. The role renders from inventory:

- template: `strfry.conf`, `nginx.conf`, `strfry.service`, `relay.nft`
- read at runtime from the node: `/etc/fips/fips.pub` (the npub) and the `fips0`
  address (`ip -6`),
- the nsec follows the fleet key convention and stays on the node:
  `~/.hermes/keys/hermes-ops/<node>.nsec`. It is never templated into the repo
  and the publish steps run with `no_log: true`.

## Converge (one node)

```bash
# via the converge queue (single-owner drain; never stampede the deploy lock)
scripts/fleet/converge_request.sh playbook-fleet-relay.yml --limit node-e
# or, once merged, through deploy.sh's queue:
scripts/deploy.sh playbook-fleet-relay.yml --limit node-e
```

## Verify (gate 6 — read back from the node / a peer, never PLAY RECAP)

From a **peer** in the mesh:

```bash
fipsctl show peers                                   # the relay node is authenticated
nak req -k 10002 -a <node-npub> ws://<node-npub>.fips:80   # the outbox it published
```

On the node itself:

```bash
ss -tlnp | grep :80            # exactly one listener: nginx @ [fips0]:80
ss -tlnp | grep 7777           # strfry @ 127.0.0.1 only
systemctl is-active fleet-relay-strfry nginx fips-firewall
```

## Outbox publication

The role publishes the node's **kind 10002** (NIP-65 relay list) and **kind 0**
profile to its own relay, signed with the node's own fleet identity
(`nak`, pinned). Both events are replaceable, so a re-converge is
state-idempotent (a fresh `created_at`, same content). Set
`relay_publish_events=false` to install the relay only (e.g. before a node has
an identity).

## Rollout

P1 converges **one** node (`--limit`). P7 fans the same playbook out to the rest
of the fleet; the relay npub is each node's existing mesh identity, so no peer
roster change is needed.
