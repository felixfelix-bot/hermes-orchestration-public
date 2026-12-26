#!/usr/bin/env python3
"""Host tests for bao_kv_merge_put.py — prove the merge-safe property.

The load-bearing property: writing ONE field must NOT delete the others. A
regression here is a fleet-wide secret-loss event, so it is tested against a
fake OpenBao that models KV-v2 semantics (whole-version replace), and the
counter-test proves the test can fail.

Run:  python3 -m pytest scripts/fleet/test_bao_kv_merge_put.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("bao_kv_merge_put", HERE / "bao_kv_merge_put.py")
mod = importlib.util.module_from_spec(SPEC)
sys.modules["bao_kv_merge_put"] = mod
SPEC.loader.exec_module(mod)


class FakeBao:
    """Models a KV-v2 secret store. A POST replaces the WHOLE version."""

    def __init__(self, initial: dict):
        self.data = dict(initial)
        self.writes = 0

    def handle(self, method, path, token, data=None):
        if method == "GET":
            return {"data": {"data": dict(self.data)}}
        if method == "POST":
            assert isinstance(data, dict) and "data" in data, "KV-v2 write needs {'data': {...}}"
            self.writes += 1
            self.data = dict(data["data"])   # whole-version replace
            return {}
        raise AssertionError(f"unexpected method {method}")


@pytest.fixture
def live_secret():
    # mirrors the real fleet shape: many fields, one of interest
    return {
        "DEEPINFRA_API_KEY": "old-doxed-key",
        "DEEPSEEK_API_KEY": "ds-key",
        "GH_TOKEN": "gh-key",
        "MATRIX_PASSWORD": "mx-pass",
        "TELNYX_API_KEY": "tx-key",
        "OPENROUTER_OXALPHA_KEY": "ox-key",
    }


@pytest.fixture
def wired(monkeypatch, live_secret):
    fake = FakeBao(live_secret)
    monkeypatch.setattr(mod, "_request", fake.handle)
    monkeypatch.setenv("OPENBAO_TOKEN", "t")
    return fake


def test_merge_preserves_all_other_fields(wired, live_secret, tmp_path):
    """THE core property: update one field, the other 5 survive."""
    vf = tmp_path / "new.key"
    vf.write_text("new-undoxed-key")
    rc = mod.main(["--path", "secret/fleet/providers",
                   "--set", "DEEPINFRA_API_KEY",
                   "--value-file", str(vf), "--yes"])
    assert rc == 0
    assert wired.data["DEEPINFRA_API_KEY"] == "new-undoxed-key"
    # every other field survived, byte-identical
    for k, v in live_secret.items():
        if k != "DEEPINFRA_API_KEY":
            assert wired.data[k] == v, f"{k} was lost or changed"


def test_merge_can_add_a_new_field(wired, live_secret, tmp_path):
    """Adding OPENROUTER_API_KEY (today only in plaintext .env) keeps the rest."""
    vf = tmp_path / "or.key"
    vf.write_text("or-key-value")
    rc = mod.main(["--path", "secret/fleet/providers",
                   "--set", "OPENROUTER_API_KEY",
                   "--value-file", str(vf), "--yes"])
    assert rc == 0
    assert wired.data["OPENROUTER_API_KEY"] == "or-key-value"
    assert len(wired.data) == len(live_secret) + 1
    for k, v in live_secret.items():
        assert wired.data[k] == v


def test_dry_run_does_not_write(wired, tmp_path):
    vf = tmp_path / "k"
    vf.write_text("v")
    rc = mod.main(["--path", "secret/fleet/providers",
                   "--set", "DEEPINFRA_API_KEY", "--value-file", str(vf)])
    assert rc == 0
    assert wired.writes == 0, "dry-run must not write"
    assert wired.data["DEEPINFRA_API_KEY"] == "old-doxed-key"


def test_refuses_empty_value(wired, tmp_path):
    """A typo must not blank a live key."""
    vf = tmp_path / "empty"
    vf.write_text("")
    rc = mod.main(["--path", "secret/fleet/providers",
                   "--set", "DEEPINFRA_API_KEY", "--value-file", str(vf), "--yes"])
    assert rc == 2
    assert wired.writes == 0
    assert wired.data["DEEPINFRA_API_KEY"] == "old-doxed-key"


def test_refuses_without_token(monkeypatch):
    monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
    monkeypatch.delenv("OPENBAO_TOKEN_FILE", raising=False)
    rc = mod.main(["--path", "secret/fleet/providers", "--set", "X", "--value", "v"])
    assert rc == 2


def test_kv_v2_path_normalisation():
    assert mod._to_kv_v2("secret/fleet/providers") == "secret/data/fleet/providers"
    assert mod._to_kv_v2("/secret/fleet/providers/") == "secret/data/fleet/providers"
    # already-normalised input passes through
    assert mod._to_kv_v2("secret/data/fleet/providers") == "secret/data/fleet/providers"


def test_verifies_value_reads_back(wired, tmp_path, monkeypatch):
    """If the store silently mangles the value, we must fail loudly."""
    vf = tmp_path / "k"
    vf.write_text("correct")

    orig = wired.handle

    def lying(method, path, token, data=None):
        r = orig(method, path, token, data)
        if method == "POST":
            wired.data["DEEPINFRA_API_KEY"] = "MANGLED"
        return r

    monkeypatch.setattr(mod, "_request", lying)
    rc = mod.main(["--path", "secret/fleet/providers",
                   "--set", "DEEPINFRA_API_KEY", "--value-file", str(vf), "--yes"])
    assert rc == 4, "must detect that the value did not read back identical"
