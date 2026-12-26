#!/usr/bin/env python3
"""Holder store-shape tests (t_983e7570 follow-up, 2026-10-06).

The holder was written against the legacy ``providers["openai-codex"]["tokens"]``
singleton, but current Hermes (``hermes auth add``, 2026.8.x) writes ONLY
``credential_pool["openai-codex"][*]`` with inline tokens. Without the pool
fallback the live router reports ``codex_auth_missing`` and fails over despite a
valid credential on disk. These tests pin both shapes and their precedence.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import codex_lane  # noqa: E402


def _write(tmp_path, data) -> Path:
    p = tmp_path / "auth.json"
    p.write_text(json.dumps(data))
    return p


def _pool_entry(access="acc", refresh="ref", **extra):
    entry = {"id": "x", "source": "manual:device_code",
             "access_token": access, "refresh_token": refresh}
    entry.update(extra)
    return entry


def test_reads_singleton_shape(tmp_path):
    auth = _write(tmp_path, {"providers": {"openai-codex": {
        "tokens": {"access_token": "A", "refresh_token": "R"}}}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.is_configured() is True
    assert h.read_tokens_unlocked() == {"access_token": "A", "refresh_token": "R"}


def test_reads_credential_pool_only_shape(tmp_path):
    """The shape current `hermes auth add` actually writes."""
    auth = _write(tmp_path, {"providers": {},
                             "credential_pool": {"openai-codex": [_pool_entry()]}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.is_configured() is True
    assert h.read_tokens_unlocked() == {"access_token": "acc", "refresh_token": "ref"}


def test_singleton_wins_over_pool(tmp_path):
    auth = _write(tmp_path, {
        "providers": {"openai-codex": {"tokens": {
            "access_token": "SINGLE", "refresh_token": "S"}}},
        "credential_pool": {"openai-codex": [_pool_entry(access="POOL", refresh="P")]}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.read_tokens_unlocked()["access_token"] == "SINGLE"


def test_newest_pool_entry_wins(tmp_path):
    auth = _write(tmp_path, {"providers": {}, "credential_pool": {"openai-codex": [
        _pool_entry(access="OLD", refresh="o", last_refresh="2026-10-01T00:00:00Z"),
        _pool_entry(access="NEW", refresh="n", last_refresh="2026-10-06T00:00:00Z"),
    ]}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.read_tokens_unlocked()["access_token"] == "NEW"


def test_incomplete_pool_entry_is_skipped(tmp_path):
    auth = _write(tmp_path, {"providers": {}, "credential_pool": {"openai-codex": [
        {"access_token": "only-access"},                       # no refresh_token
        _pool_entry(access="GOOD", refresh="g"),
    ]}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.read_tokens_unlocked() == {"access_token": "GOOD", "refresh_token": "g"}


def test_no_credential_is_none_not_raise(tmp_path):
    auth = _write(tmp_path, {"providers": {}, "credential_pool": {"zai": [{}]}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.read_tokens_unlocked() is None
    assert h.is_configured() is False


def test_missing_or_corrupt_file_is_none(tmp_path):
    h = codex_lane.CodexOAuthHolder(auth_path=tmp_path / "nope.json")
    assert h.read_tokens_unlocked() is None


def test_force_refresh_refreshes_even_when_unexpired(tmp_path, monkeypatch):
    """Server-side invalidation has no exp signal, so force_refresh must not
    take the get_token fast path."""
    auth = _write(tmp_path, {"providers": {"openai-codex": {
        "tokens": {"access_token": "OLD", "refresh_token": "R"}}}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    monkeypatch.setattr(
        h, "refresh",
        lambda rt, timeout_seconds=None: {"access_token": "NEW", "refresh_token": "R2"})
    fresh = h.force_refresh()
    assert fresh["access_token"] == "NEW"
    data = json.loads(auth.read_text())
    assert data["providers"]["openai-codex"]["tokens"]["access_token"] == "NEW"
    assert data["providers"]["openai-codex"]["tokens"]["refresh_token"] == "R2"


def test_force_refresh_without_credential_raises(tmp_path):
    h = codex_lane.CodexOAuthHolder(auth_path=tmp_path / "none.json")
    try:
        h.force_refresh()
    except codex_lane.CodexAuthUnavailable as exc:
        assert exc.code == "codex_auth_missing"
    else:
        raise AssertionError("expected CodexAuthUnavailable")


def test_newer_pool_entry_beats_stale_singleton(tmp_path):
    """A fresh `hermes auth add` (pool-only timestamp) must not be shadowed by a
    stale singleton token (rotation/family-invalidation risk)."""
    auth = _write(tmp_path, {
        "providers": {"openai-codex": {
            "tokens": {"access_token": "OLD", "refresh_token": "o"},
            "last_refresh": "2026-10-01T00:00:00Z"}},
        "credential_pool": {"openai-codex": [
            _pool_entry(access="NEW", refresh="n", last_refresh="2026-10-06T00:00:00Z")]}})
    h = codex_lane.CodexOAuthHolder(auth_path=auth)
    assert h.read_tokens_unlocked()["access_token"] == "NEW"
