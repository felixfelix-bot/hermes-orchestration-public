#!/usr/bin/env python3
"""Contract tests for roles/97-discord-platform (single-owner Discord voice)."""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/97-discord-platform"
TASKS = (ROLE / "tasks/main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
CONFIG = json.loads((ROOT / "state/fleet/discord_platform.json").read_text())
PLAYBOOK = (ROOT / "playbook-driving-harness.yml").read_text()
X280 = yaml.safe_load((ROOT / "host_vars/node-f.yml").read_text())


def test_disabled_by_default_and_single_owner_playbook():
    assert DEFAULTS["fleet_discord_enabled"] is False
    assert "97-discord-platform" in PLAYBOOK
    assert "hosts: driving_nodes" in PLAYBOOK
    assert X280.get("discord_install_deps") is True


def test_state_config_is_non_secret_and_has_required_fields():
    for key in ("allowed_users", "text_channel_id", "voice_channel_id",
                "voice_channel_inactivity_timeout_seconds"):
        assert key in CONFIG, key
    raw = (ROOT / "state/fleet/discord_platform.json").read_text().lower()
    assert "discord_bot_token=" not in raw
    assert "token" not in [k.lower() for k in CONFIG]


def test_role_fails_closed_and_uses_0600_env_file_for_token():
    assert "discord.py[voice]==2.7.1" in DEFAULTS["discord_pip_package"]
    assert "mode: \"0600\"" in TASKS
    assert "no_log: true" in TASKS
    assert "EnvironmentFile=%h/.config/hermes-discord.env" in TASKS
    assert "Assert Discord owner config is complete" in TASKS
    assert "discord_token_stat.stat.exists" in TASKS
    # Default token source must not be the shared opencode secrets dir (role 53
    # copies that whole dir to other opencode nodes).
    assert "opencode/secrets" not in DEFAULTS["discord_token_src"]
    assert "hermes-secrets" in DEFAULTS["discord_token_src"]


def test_role_verifies_opus_and_has_non_owner_teardown():
    assert "libopus" in TASKS and "load_opus" in TASKS
    assert "Remove gateway Discord drop-in (disabled/non-owner)" in TASKS
    assert "Remove Discord env file (disabled/non-owner)" in TASKS
    assert "state: absent" in TASKS
    assert "hermes-gateway.service" in TASKS + (ROLE / "handlers/main.yml").read_text()
