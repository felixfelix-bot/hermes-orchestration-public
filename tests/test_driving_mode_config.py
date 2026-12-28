#!/usr/bin/env python3
"""Tests for repo-owned driving-mode config + the narrow live applier."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DELTA = ROOT / "config/desired/profiles/manager.delta.yaml"
MANAGED = ROOT / "config/policy/managed.json"
APPLIER = ROOT / "state/manager/scripts/apply_driving_config.py"
SOUL = ROOT / "state/manager/SOUL.md"


def test_manager_delta_has_driving_personality_and_voice_defaults():
    d = yaml.safe_load(DELTA.read_text())
    prompt = d["agent"]["personalities"]["driving"]
    low = prompt.lower()
    assert "1-2 short spoken sentences" in low
    assert "never output raw urls" in low
    assert "code blocks" in low and "file paths" in low
    assert "opencode" in low and "pi" in low
    assert d["voice"]["auto_tts"] is False
    # Existing manager delta keys must survive.
    assert d["model"]["default"] == "tier/fleet-3"
    assert d["agent"]["max_turns"] == 50


def test_driving_and_discord_keys_are_configctl_managed():
    m = json.loads(MANAGED.read_text())
    keys = m["profile_config"]["managed_keys"]
    for wanted in ("agent.personalities.driving", "voice.auto_tts",
                   "discord.channel_prompts.*",
                   "discord.voice_channel_inactivity_timeout_seconds"):
        assert wanted in keys, wanted


def test_applier_merges_only_driving_keys_and_preserves_live_state(tmp_path):
    cfg = tmp_path / "config.yaml"
    live = {
        "model": {"default": "tier/fleet-3"},
        "signal": {"channel_prompts": {"group:abc": "keep me"}},
        "agent": {"max_turns": 50, "personalities": {"felix": "keep felix"}},
        "voice": {"auto_tts": True, "record_key": "ctrl+b"},
        "secrets": {"api_key": "do-not-touch"},
    }
    cfg.write_text(yaml.safe_dump(live, sort_keys=False))
    r = subprocess.run([sys.executable, str(APPLIER), "--config", str(cfg),
                        "--desired", str(DELTA)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = yaml.safe_load(cfg.read_text())
    delta = yaml.safe_load(DELTA.read_text())
    assert out["agent"]["personalities"]["driving"] == delta["agent"]["personalities"]["driving"]
    assert out["agent"]["personalities"]["felix"] == "keep felix"
    assert out["voice"]["auto_tts"] is False
    assert out["voice"]["record_key"] == "ctrl+b"
    assert out["signal"]["channel_prompts"]["group:abc"] == "keep me"
    assert out["secrets"]["api_key"] == "do-not-touch"
    assert "SET " in r.stdout

    # Idempotent second run + check mode clean.
    r2 = subprocess.run([sys.executable, str(APPLIER), "--config", str(cfg),
                         "--desired", str(DELTA)], capture_output=True, text=True)
    assert r2.returncode == 0 and "changed=0" in r2.stdout
    rc = subprocess.run([sys.executable, str(APPLIER), "--config", str(cfg),
                         "--desired", str(DELTA), "--check"], capture_output=True, text=True)
    assert rc.returncode == 0 and "drift=0" in rc.stdout


def test_applier_check_detects_drift_and_discord_prompt_preserves_other_chats(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"discord": {"channel_prompts": {"old": "stay"}}}, sort_keys=False))
    delta = tmp_path / "delta.yaml"
    apply_delta = yaml.safe_load(DELTA.read_text())
    delta.write_text(yaml.safe_dump(apply_delta, sort_keys=False))
    disc = tmp_path / "discord.json"
    disc.write_text(json.dumps({"text_channel_id": "12345",
                                "voice_channel_inactivity_timeout_seconds": 0}))
    rc = subprocess.run([sys.executable, str(APPLIER), "--config", str(cfg),
                         "--desired", str(delta), "--discord-config", str(disc),
                         "--check"], capture_output=True, text=True)
    assert rc.returncode == 1 and "DRIFT discord.channel_prompts.12345" in rc.stdout
    r = subprocess.run([sys.executable, str(APPLIER), "--config", str(cfg),
                        "--desired", str(delta), "--discord-config", str(disc)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = yaml.safe_load(cfg.read_text())
    assert out["discord"]["channel_prompts"]["old"] == "stay"
    assert "DRIVING MODE" in out["discord"]["channel_prompts"]["12345"]
    assert out["discord"]["voice_channel_inactivity_timeout_seconds"] == 0


def test_soul_policy_mentions_driving_wrappers_and_router():
    text = SOUL.read_text()
    for needle in ("Driving mode, OpenCode and pi", "/personality driving",
                   "hermes-opencode", "hermes-pi", "flat-market live router"):
        assert needle in text, needle
