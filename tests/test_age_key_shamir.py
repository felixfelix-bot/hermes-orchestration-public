#!/usr/bin/env python3
"""Unit tests for the age-key Shamir custody tool (workstream C)."""
from __future__ import annotations

import importlib.util
import itertools
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load():
    path = ROOT / "scripts" / "fleet" / "age_key_shamir.py"
    spec = importlib.util.spec_from_file_location("age_key_shamir", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["age_key_shamir"] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def test_every_k_subset_reconstructs() -> None:
    secret = b"AGE-SECRET-KEY-1TESTTESTTESTTESTTESTTESTTESTTESTTEST\n"
    shares = mod.split(secret, 5, 3)
    for combo in itertools.combinations(shares, 3):
        assert mod.combine(list(combo)) == secret


def test_k_minus_one_does_not_reconstruct() -> None:
    secret = b"AGE-SECRET-KEY-1TOPSECRETMATERIALabcdef0123456789\n"
    shares = mod.split(secret, 5, 3)
    for combo in itertools.combinations(shares, 2):
        assert mod.combine(list(combo)) != secret


def test_shares_are_indexed_and_distinct() -> None:
    shares = mod.split(b"hello world", 5, 3)
    assert [s[0] for s in shares] == [1, 2, 3, 4, 5]
    assert len({bytes(s) for s in shares}) == 5


def test_duplicate_share_rejected() -> None:
    shares = mod.split(b"abc", 3, 2)
    try:
        mod.combine([shares[0], shares[0], shares[2]])
    except ValueError:
        return
    raise AssertionError("duplicate x-index must be rejected")


def test_bad_parameters_rejected() -> None:
    for n, k in [(5, 6), (0, 0), (256, 3)]:
        try:
            mod.split(b"x", n, k)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for n={n} k={k}")
