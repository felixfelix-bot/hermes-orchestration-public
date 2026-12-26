# 19-ops-identity

Provisions the per-node **Hermes ops identity** (`~/.hermes/keys/hermes-ops/<node>.{nsec,npub}`,
raw hex) plus `bot/hermes_ops.json` `node_nsec`.

- Closes the Phase U gap: `hermes_node_id = SHA-256(x-only pubkey)[:16]` (the
  Hermes-root election id) and the Buzz responder both need this key, but no role
  generated it before.
- Uses system `python3` + its `cryptography` (secp256k1) — no `nak` dependency,
  and no dependency on the agent venv layout. Output verified to match
  `nak key public` for the same key. Idempotent — an existing key is never
  overwritten. A `/usr/bin/python3 -c "import cryptography"` precondition can be
  ensured by adding `python3-cryptography` to the node packages.
- Wire-up: `playbook-node.yml` (after `00-bootstrap`). Set `ops_identity_enabled=false`
  to skip on consumer-only nodes.
