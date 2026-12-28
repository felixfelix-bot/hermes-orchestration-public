#!/usr/bin/env python3
"""make_ops_identity.py — generate a node's Hermes ops identity (Phase U/W4).

Writes `~/.hermes/keys/hermes-ops/<node>.nsec` (raw 32-byte hex private scalar)
and `<node>.npub` (x-only pubkey hex) — the exact format the fleet uses
(`hermes_node_id = SHA-256(x-only pubkey)[:16]`). Idempotent: never overwrites.

Uses system python3 + `cryptography` (secp256k1); output verified to match
`nak key public` for the same key.

Usage: make_ops_identity.py <node> <key_dir> [--force]
"""
from __future__ import annotations

import pathlib
import sys


def generate(node: str, key_dir: pathlib.Path, force: bool = False) -> str:
    key_dir.mkdir(parents=True, exist_ok=True)
    nsec, npub = key_dir / f"{node}.nsec", key_dir / f"{node}.npub"
    if nsec.exists() and not force:
        return "exists"
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256K1())
    nsec.write_text(k.private_numbers().private_value.to_bytes(32, "big").hex() + "\n")
    npub.write_text(k.public_key().public_numbers().x.to_bytes(32, "big").hex() + "\n")
    nsec.chmod(0o600)
    npub.chmod(0o600)
    return "generated"


def main(argv: list[str]) -> int:
    force = "--force" in argv
    args = [a for a in argv if a != "--force"]
    if len(args) != 2:
        print("usage: make_ops_identity.py <node> <key_dir> [--force]", file=sys.stderr)
        return 2
    print(generate(args[0], pathlib.Path(args[1]), force))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
