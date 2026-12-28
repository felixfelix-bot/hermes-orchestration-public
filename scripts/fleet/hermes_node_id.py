#!/usr/bin/env python3
"""hermes_node_id.py — a Hermes node id derived exactly like a FIPS node_addr.

`node_addr = SHA-256(x-only pubkey)[:16]` (see fips/src/identity/node_addr.rs).
Here the x-only pubkey comes from the node's **Hermes ops identity**
(`~/.hermes/keys/hermes-ops/<node>.npub`), so the Hermes root is independent of
the FIPS transport root: all Hermes nodes agree on `min(hermes_node_id)` while
the global FIPS root (possibly a non-Hermes peer like `andre`) is irrelevant.

Usage:
  hermes_node_id.py [--npub NPUB | --key-dir DIR | --node ID] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
KEYS = HERMES / "keys" / "hermes-ops"

_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]


def _polymod(values: list[int]) -> int:
    chk = 1
    for v in values:
        top = chk >> 25
        chk = ((chk & 0x1FFFFFF) << 5) ^ v
        for i in range(5):
            chk ^= _GEN[i] if ((top >> i) & 1) else 0
    return chk


def _hrp_expand(hrp: str) -> list[int]:
    return [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]


def bech32_decode(bech: str) -> tuple[str, bytes]:
    if any(ord(c) < 33 or ord(c) > 126 for c in bech):
        raise ValueError("invalid bech32 characters")
    if bech.lower() != bech and bech.upper() != bech:
        raise ValueError("mixed case bech32")
    bech = bech.lower()
    pos = bech.rfind("1")
    if pos < 1 or pos + 7 > len(bech):
        raise ValueError("invalid bech32 separator")
    hrp, data_part = bech[:pos], bech[pos + 1:]
    data = []
    for c in data_part:
        if c not in _CHARSET:
            raise ValueError(f"invalid bech32 data char {c!r}")
        data.append(_CHARSET.index(c))
    if _polymod(_hrp_expand(hrp) + data) != 1:
        raise ValueError("bech32 checksum failed")
    payload = data[:-6]  # strip checksum
    # 5-bit -> 8-bit
    acc = bits = 0
    out = bytearray()
    for v in payload:
        acc = (acc << 5) | v
        bits += 5
        while bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 0xFF)
    return hrp, bytes(out)


def node_id_from_xonly(xonly: bytes) -> str:
    """The FIPS node_addr rule: first 16 bytes of SHA-256(x-only pubkey)."""
    if len(xonly) != 32:
        raise ValueError(f"x-only pubkey must be 32 bytes, got {len(xonly)}")
    return hashlib.sha256(xonly).hexdigest()[:32]


def node_id_from_npub(npub: str) -> str:
    hrp, payload = bech32_decode(npub)
    if hrp != "npub" or len(payload) != 32:
        raise ValueError(f"not a 32-byte npub (hrp={hrp}, len={len(payload)})")
    return node_id_from_xonly(payload)


def parse_pubkey(text: str) -> bytes:
    """Accept a 64-hex x-only pubkey (the fleet's <node>.npub format) or bech32."""
    t = text.strip()
    if len(t) == 64:
        return bytes.fromhex(t)  # raises ValueError on non-hex
    return bech32_decode(t)[1]


def node_id_from_pubkey_text(text: str) -> str:
    return node_id_from_xonly(parse_pubkey(text))


def load_npub(node: str | None, key_dir: Path = KEYS) -> str:
    if node:
        p = key_dir / f"{node}.npub"
        if p.exists():
            return p.read_text().strip()
    # else: the single .npub in the dir
    npubs = sorted(key_dir.glob("*.npub"))
    if len(npubs) == 1:
        return npubs[0].read_text().strip()
    raise FileNotFoundError(f"ambiguous or missing npub in {key_dir}")


def mesh_cidr_from_npub(npub: str) -> str:
    """The peer's FIPS tunnel address as a single-host IPv6 CIDR (/128).

    Verified against the live fleet (node-b, node-a): the daemon builds the
    tunnel address as b"\\xfd" + SHA-256(x-only pubkey)[:15] — NOT the same
    bytes as `node_addr` (which is the first 16 bytes with no fd prefix).
    Used to source-scope mesh ingress rules — see roles/17-root-active
    (audit 2026-12-04 C2/H3).
    """
    _hrp, xonly = bech32_decode(npub)
    if len(xonly) != 32:
        raise ValueError(f"not a 32-byte npub (len={len(xonly)})")
    digest = hashlib.sha256(xonly).digest()
    return f"{ipaddress.IPv6Address(bytes([0xFD]) + digest[:15])}/128"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Hermes node id (FIPS node_addr rule)")
    ap.add_argument("--npub", default=None)
    ap.add_argument("--node", default=os.environ.get("FLEET_NODE"))
    ap.add_argument("--key-dir", default=str(KEYS))
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--cidrs",
        default=None,
        help="Comma-separated npubs; print each peer's fd00::/8 tunnel CIDR, one per "
        "line. An unparseable entry is skipped with a note on stderr.",
    )
    args = ap.parse_args(argv)

    if args.cidrs is not None:
        out = []
        for entry in [e.strip() for e in args.cidrs.split(",") if e.strip()]:
            try:
                out.append(mesh_cidr_from_npub(entry))
            except Exception as exc:  # noqa: BLE001 — report, never silently widen
                print(f"skip {entry[:16]}…: {exc}", file=sys.stderr)
        for cidr in out:
            print(cidr)
        return 0 if out else 1

    npub = args.npub or load_npub(args.node, Path(args.key_dir))
    nid = node_id_from_pubkey_text(npub)
    if args.json:
        print(json.dumps({"node": args.node, "npub": npub, "hermes_node_id": nid}))
    else:
        print(nid)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
