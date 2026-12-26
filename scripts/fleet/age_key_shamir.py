#!/usr/bin/env python3
"""age_key_shamir.py — split/combine the sops age key via Shamir 3-of-5.

Custody for the fleet root of trust (PLAN-secret-authority-local, workstream C).
The age private key is never held whole on any single local node; no threshold
of nodes can be read without the operator combining k shares.

Implementation: Shamir secret sharing over GF(2^8) (AES polynomial 0x1b), one
polynomial per byte with a random degree-(k-1) leading part. A share is one byte
(x-index, 1..255) followed by the per-byte evaluations. No third-party deps.

Usage:
  age_key_shamir.py split  --in age.key --n 5 --k 3 --out-dir SHARES/
  age_key_shamir.py combine --share SHARES/1 --share SHARES/3 --share SHARES/5 \\
                           --out age.key
  age_key_shamir.py verify --in age.key --n 5 --k 3     # self-test round-trip

Shares are written 0600. `combine` refuses duplicate x-indices.
"""
from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

MAX_SHARES = 255


def _gmul(a: int, b: int) -> int:
    """Multiply in GF(2^8) mod the AES polynomial x^8+x^4+x^3+x+1."""
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return p & 0xFF


def _gpow(a: int, e: int) -> int:
    r = 1
    while e:
        if e & 1:
            r = _gmul(r, a)
        a = _gmul(a, a)
        e >>= 1
    return r


def _ginv(a: int) -> int:
    if a == 0:
        raise ZeroDivisionError("no inverse of 0 in GF(256)")
    return _gpow(a, 254)


def split(secret: bytes, n: int, k: int) -> list[bytes]:
    if not (1 <= k <= n <= MAX_SHARES):
        raise ValueError(f"need 1 <= k <= n <= {MAX_SHARES} (got n={n}, k={k})")
    # Random polynomial coefficients per byte index: degree k-1, constant = secret.
    coeffs = [secrets.token_bytes(len(secret)) for _ in range(k - 1)]
    shares: list[bytearray] = [bytearray() for _ in range(n)]
    for x in range(1, n + 1):
        share = bytearray([x])
        for idx in range(len(secret)):
            acc = secret[idx]
            for power, co in enumerate(coeffs, start=1):
                acc ^= _gmul(co[idx], _gpow(x, power))
            share.append(acc)
        shares[x - 1] = share
    return [bytes(s) for s in shares]


def combine(shares: list[bytes]) -> bytes:
    if not shares:
        raise ValueError("no shares provided")
    xs = [s[0] for s in shares]
    if len(set(xs)) != len(xs):
        raise ValueError("duplicate share x-indices")
    if 0 in xs:
        raise ValueError("invalid share index 0")
    length = len(shares[0]) - 1
    if any(len(s) - 1 != length for s in shares):
        raise ValueError("shares have inconsistent lengths")
    ys = [s[1:] for s in shares]
    out = bytearray(length)
    for i, xi in enumerate(xs):
        num = 1
        den = 1
        for j, xj in enumerate(xs):
            if i == j:
                continue
            num = _gmul(num, xj)        # (0 xor xj) == xj in GF(2)
            den = _gmul(den, xi ^ xj)
        coeff = _gmul(num, _ginv(den))
        for b in range(length):
            out[b] ^= _gmul(ys[i][b], coeff)
    return bytes(out)


def _read(path: Path) -> bytes:
    return path.read_bytes()


def _write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = path.open("wb")
    try:
        fd.write(data)
    finally:
        fd.close()
    path.chmod(mode)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Shamir split/combine the age key")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("split")
    sp.add_argument("--in", dest="src", required=True)
    sp.add_argument("--n", type=int, default=5)
    sp.add_argument("--k", type=int, default=3)
    sp.add_argument("--out-dir", required=True)
    sp.add_argument("--prefix", default="age-share")

    cp = sub.add_parser("combine")
    cp.add_argument("--share", action="append", required=True)
    cp.add_argument("--out", required=True)

    vp = sub.add_parser("verify")
    vp.add_argument("--in", dest="src", required=True)
    vp.add_argument("--n", type=int, default=5)
    vp.add_argument("--k", type=int, default=3)

    args = ap.parse_args(argv)

    if args.cmd == "split":
        secret = _read(Path(args.src))
        shares = split(secret, args.n, args.k)
        outdir = Path(args.out_dir)
        paths = []
        for i, share in enumerate(shares, start=1):
            p = outdir / f"{args.prefix}-{i}"
            _write(p, share)
            paths.append(str(p))
        print(f"split: n={args.n} k={args.k} -> " + ", ".join(paths))
        return 0

    if args.cmd == "combine":
        shares = [_read(Path(p)) for p in args.share]
        secret = combine(shares)
        _write(Path(args.out), secret)
        print(f"combine: {len(shares)} shares -> {args.out}")
        return 0

    if args.cmd == "verify":
        secret = _read(Path(args.src))
        shares = split(secret, args.n, args.k)
        # every k-subset must reconstruct; any k-1 must not
        subset = shares[:args.k]
        assert combine(subset) == secret, "round-trip failed"
        if args.k > 1:
            assert combine(shares[:args.k - 1]) != secret, "k-1 leaked the secret"
        print(f"verify: {args.k}-of-{args.n} round-trip OK; k-1 does not reconstruct")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
