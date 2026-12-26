# 03-fips-mesh

Makes a **private FIPS mesh** the fleet transport, config-as-code (Phase R,
[ADR-018](../../docs/adr/ADR-018-fips-fleet-mesh.md)).

FIPS is a self-organizing encrypted mesh over Nostr identities. Identity is
self-generated (no accounts, no setup keys), so this replaces NetBird, whose
enrollment needs a dashboard/SaaS control plane (ADR-017).

## Privacy invariants (why this is *private*)

- **No `node.rendezvous.nostr`** in the rendered config ⇒ public Nostr discovery
  stays off (`enabled` defaults to `false`) and the node never touches the public
  FIPS relays or their bloom-filter traffic.
- **`node.rendezvous.lan.enabled: true` + `scope: hermes-fleet`** ⇒ same-LAN
  pairing via mDNS, isolated to nodes advertising the same scope.
- **Strict ACL**: `peers.allow` lists fleet npubs, `peers.deny` contains `ALL`
  ⇒ allowlist-strict admission.
- **`/etc/fips/hosts`** is rendered from the fleet roster; the upstream package's
  public test-mesh entries are removed.

## Data (source of truth)

- `state/fleet/fips.json` — mesh policy (scope, port, external peers, ACL extras).
- `state/fleet/nodes.json` — each node's `fips_npub`; optional `fips_addr`
  (`host:2121`) for off-LAN nodes. Same-LAN nodes leave it empty and pair via
  rendezvous.

## Two-phase join

1. Apply the role (the roster may not yet list the new node) → it generates
   `/etc/fips/fips.pub`.
2. Read that npub, add it to `nodes.json`, re-apply to all nodes (peers + ACL).

## Verify

```bash
fipsctl show peers                                   # authenticated peers
resolvectl query node-e.fips                           # <alias>.fips
ping6 -c3 node-e.fips
grep -c rendezvous.nostr /etc/fips/fips.yaml         # expect 0
tail -1 /etc/fips/peers.deny                         # ALL
```

Install is pinned to the upstream release `fips_{{ fips_version }}_amd64.deb`
(sha256 verified). Rollback artifacts are recorded in
`docs/PLAN-hotfix-to-iac-and-dispatch.md` Phase R.

### v0.5.3 notes (checked before rollout)

- **Firewall-safe here.** The package's `/etc/fips/fips.nft` changes only
  cosmetically between 0.5.1 and 0.5.3: the mesh interface name moves into a
  `define` statement (`fips_if`, defaulting to `fips0`) and the default-deny +
  `include fips.d/*.nft` drop-in model is unchanged, so our rendered
  `ssh.nft`/`hermes.nft` drop-ins keep working. The upstream warning to add a
  `src`-zone SSH rule before upgrading is **OpenWrt fw4 zone** semantics
  (fips-mesh-setup moves `fips0` into its own zone) and does not apply to
  Debian/Ubuntu nftables hosts.
- **If `tun.name` is ever changed** from the default `fips0`, the package's
  `fips.nft` `fips_if` define must be updated to match and `fips-firewall`
  reloaded — until then the table polices an interface that carries no mesh
  traffic, and every listener on the renamed TUN is reachable from the mesh.
  The daemon logs a warning at start when the loaded table is scoped to
  another interface.

## Peer direction (egress-only peers)

The fleet transport is **one-way** for non-fleet peers. The operator laptop T14 is
the **trusted operator machine that AI does not touch**: access is *T14 → fleet*,
**never fleet → T14**.

- Fleet nodes (`[hermes]`) set `fips_allow_mesh_ingress: true` (default) — they
  open SSH + management ports on `fips0`.
- Egress-only peers (`[fips_peers]`, e.g. `t14`) set
  **`fips_allow_mesh_ingress: false`** — the role *removes* the `fips.d/ssh.nft`
  and `fips.d/hermes.nft` drop-ins, so the package `fips.nft` baseline
  default-denies `fips0` inbound. No fleet node can SSH into (or hit a service
  on) the peer.
- Peers are never added to `[hermes]`, so role `69-fleet-ssh-mesh` never
  authorizes fleet keys on them.

Verify on an egress-only peer:

```bash
ls /etc/fips/fips.d/        # expect: (empty) — no ssh.nft / hermes.nft
sudo nft list table inet fips   # inbound on fips0: default drop
```

Role `03-fips-mesh` ALSO applies the peer SSH posture (config-as-code, no script):

- `/etc/ssh/sshd_config.d/00-hermes-keys-only.conf` — keys-only (password auth
  off, root login off, `AuthenticationMethods publickey`).
- `/etc/ssh/sshd_config.d/00-hermes-loopback.conf` — `ListenAddress 127.0.0.1`
  / `::1`, so no fleet or LAN host can open an SSH session on the peer.

```bash
sudo sshd -T | grep -E 'passwordauthentication|permitrootlogin|listenaddress'
```
