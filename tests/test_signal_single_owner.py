#!/usr/bin/env python3
"""WS-Signal: single-owner gate + runbook invariants."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_role88_enforces_single_owner():
    text = (ROOT / "roles" / "88-signal-owner" / "tasks" / "main.yml").read_text()
    assert "gateway_enabled" in text
    assert "fleet_signal_enabled" in text
    assert "hermes-gateway-idle-restart.timer" in text
    assert "signal-cli-watchdog.timer" in text
    assert "systemd/hermes-gateway.service" in text


def test_governance_includes_role88():
    text = (ROOT / "playbook-governance.yml").read_text()
    assert "88-signal-owner" in text
    dedicated = (ROOT / "playbook-signal-owner.yml").read_text()
    assert "88-signal-owner" in dedicated


def test_idle_restart_cron_is_gateway_owner_only():
    text = (ROOT / "roles" / "46-cron-dispatcher" / "tasks" / "main.yml").read_text()
    assert "gateway-idle-restart" in text
    assert "gateway_enabled" in text


def test_canonical_gateway_unit_has_no_signal_cli_want():
    text = (ROOT / "systemd" / "hermes-gateway.service").read_text()
    assert "signal-cli" not in text


def test_runbook_covers_duplicate_and_prekey_recovery():
    text = (ROOT / "docs" / "RUNBOOK-signal-single-owner.md").read_text()
    assert "InvalidKeyIdException" in text
    assert "signal-cli link" in text
    assert "account.db-wal" in text
    assert "fleet_signal_enabled" in text


def test_role88_installs_owner_conditions_and_markers():
    text = (ROOT / "roles" / "88-signal-owner" / "tasks" / "main.yml").read_text()
    assert "owner-gate.conf" in text
    assert "ConditionPathExists" in text
    assert "bot/gateway_enabled" in text
    assert "bot/signal_cli_enabled" in text
