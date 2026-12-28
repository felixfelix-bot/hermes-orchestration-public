#!/usr/bin/env python3
"""FIPS-forward follower guard in the proxy watchdog (2026-10-12)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / "scripts" / "fleet" / "proxy_watchdog.sh").read_text()


def test_follower_guard_present():
    assert "router-forward.env" in SRC
    assert "router-share-forward.service" in SRC


def test_follower_guard_precedes_start_logic():
    guard = SRC.index("router-forward.env")
    start = SRC.index("systemctl --user start zai-proxy.service")
    assert guard < start


def test_follower_guard_exits():
    seg = SRC[SRC.index('if [ -s "$HOME/.config/router-forward.env"'):][:400]
    assert "exit 0" in seg
