#!/usr/bin/env python3
"""Tests for Phase M: friend lane removed + ours recovery guard."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"
FLEET = ROOT / "scripts" / "fleet"
for p in (str(FLEET), str(ENGINE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import zai_ours_recovery_guard as g  # noqa: E402


# ── M0: the friend loader is gone ───────────────────────────────────────────
def test_friend_loader_removed_from_proxy():
    src = (ENGINE / "zai_proxy.py").read_text()
    assert 'keys["friend"]' not in src
    assert 'line.startswith("ZAI_API_KEY=")' not in src


# ── M3: recovery guard ──────────────────────────────────────────────────────
def test_no_alert_when_healthy():
    assert g.should_alert(True, 10, 0, now=1000) is False


def test_no_alert_when_legitimately_capped():
    assert g.should_alert(False, 95, 0, now=1000) is False


def test_no_alert_while_backing_off():
    assert g.should_alert(False, 10, backoff_until=2000, now=1000) is False


def test_alert_when_unhealthy_post_reset():
    assert g.should_alert(False, 5, backoff_until=0, now=1000) is True
    assert g.should_alert(False, 5, backoff_until=999, now=1000) is True


def test_threshold_boundary():
    assert g.should_alert(False, 60, 0, now=1000) is False   # == threshold: capped
    assert g.should_alert(False, 59.9, 0, now=1000) is True
