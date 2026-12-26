#!/usr/bin/env python3
"""Regression tests for the scheduler's stale-freeze self-heal (2026-10-08).

Four nodes sat `.dispatch_frozen` for days because their freeze-guard timer was
disabled; `_frozen()` blocked all dispatch. A freeze older than the policy ttl
(with stale_clear on) must not block, and should be cleared in place.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "fleet"))

import fleet_scheduler as fs  # type: ignore


def _setup(tmp_path, monkeypatch, ttl=1800, stale_clear=True, age_s=0, marker=True):
    hermes = tmp_path / "hermes"
    bot = hermes / "bot"
    bot.mkdir(parents=True)
    (bot / "freeze_policy.json").write_text(
        json.dumps({"ttl_s": ttl, "stale_clear": stale_clear}))
    monkeypatch.setattr(fs, "HERMES", hermes)
    monkeypatch.setattr(fs, "BOT", bot)
    df = bot / ".dispatch_frozen"
    if marker:
        df.write_text("")
        old = time.time() - age_s
        os.utime(df, (old, old))
    return df


def test_fresh_freeze_blocks_and_persists(tmp_path, monkeypatch):
    df = _setup(tmp_path, monkeypatch, age_s=60)
    assert fs._frozen() is True
    assert df.exists()


def test_stale_freeze_does_not_block_and_is_cleared(tmp_path, monkeypatch):
    df = _setup(tmp_path, monkeypatch, age_s=7200)  # 2h > 30m ttl
    assert fs._stale_dispatch_frozen() is True
    assert fs._frozen() is False
    assert not df.exists()  # self-healed


def test_sticky_freeze_ttl_zero_is_kept(tmp_path, monkeypatch):
    df = _setup(tmp_path, monkeypatch, ttl=0, age_s=7200)
    assert fs._stale_dispatch_frozen() is False
    assert fs._frozen() is True
    assert df.exists()


def test_stale_clear_false_keeps_freeze(tmp_path, monkeypatch):
    df = _setup(tmp_path, monkeypatch, stale_clear=False, age_s=7200)
    assert fs._stale_dispatch_frozen() is False
    assert fs._frozen() is True
    assert df.exists()


def test_no_marker_is_not_frozen(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, marker=False)
    assert fs._frozen() is False
