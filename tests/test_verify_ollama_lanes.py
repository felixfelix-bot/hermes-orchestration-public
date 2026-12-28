#!/usr/bin/env python3
"""Tests for the deployable Ollama lane audit helper (no real keys/network)."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fleet" / "verify_ollama_lanes.py"

spec = importlib.util.spec_from_file_location("verify_ollama_lanes_t", SCRIPT)
vol = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = vol
spec.loader.exec_module(vol)


def test_module_search_paths_repo_and_deployed_layout(tmp_path):
    repo_paths = vol.module_search_paths(ROOT / "scripts" / "fleet")
    assert (ROOT / "scripts" / "engine" / "src") in repo_paths
    deployed_bot = tmp_path / "bot"
    (deployed_bot / "src").mkdir(parents=True)
    bot_paths = vol.module_search_paths(deployed_bot)
    assert deployed_bot / "src" in bot_paths


def test_deployed_copy_imports_ollama_lanes_from_sibling_src(tmp_path):
    # Mirror the role-29 deployed layout: <bot>/verify_ollama_lanes.py + <bot>/src/
    bot = tmp_path / "bot"
    (bot / "src").mkdir(parents=True)
    shutil.copy(SCRIPT, bot / "verify_ollama_lanes.py")
    shutil.copy(ROOT / "scripts" / "engine" / "src" / "ollama_lanes.py",
                bot / "src" / "ollama_lanes.py")
    registry = tmp_path / "ollama_lanes.yaml"
    registry.write_text(
        "version: 1\nlanes:\n  ollama_cloud:\n"
        "    account_alias: ollama_cloud_1\n"
        "    key_env: OLLAMA_CLOUD_API_KEY\n"
        "    plan: monthly_budget\n    monthly_budget: true\n"
        "    quota_windows: [session, weekly, monthly]\n")
    envf = tmp_path / "providers.env"
    envf.write_text("OLLAMA_CLOUD_API_KEY=test-secret\n")
    r = subprocess.run(
        [sys.executable, str(bot / "verify_ollama_lanes.py"),
         "--registry", str(registry), "--env-file", str(envf), "--json"],
        capture_output=True, text=True, env={**os.environ, "HERMES_OLLAMA_LANES": str(registry)})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is True
    row = out["lanes"][0]
    assert row["lane"] == "ollama_cloud"
    assert row["present"] is True
    assert len(row["key_fp"]) == 12
    assert "test-secret" not in r.stdout


def test_read_env_collects_all_ollama_keys_for_retired_key_audit(tmp_path):
    f = tmp_path / "e.env"
    f.write_text("OLLAMA_CLOUD_API_KEY=a\nOLLAMA_CLOUD_API_KEY_2=b\n"
                 "OLLAMA_CLOUD_API_KEY_3_STOIC_HERSCHEL_499=c\n"
                 "OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477=d\nOTHER=x\n")
    vals = vol._read_env([f])
    assert set(vals) == {
        "OLLAMA_CLOUD_API_KEY", "OLLAMA_CLOUD_API_KEY_2",
        "OLLAMA_CLOUD_API_KEY_3_STOIC_HERSCHEL_499",
        "OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477"}


def test_runtime_dir_providers_env_is_a_default_env_source():
    text = SCRIPT.read_text()
    assert "hermes-openbao" in text and "providers.env" in text
    assert "XDG_RUNTIME_DIR" in text


def test_role29_deploys_verify_ollama_lanes_and_applies_desired_aux_tiers():
    role = Path(ROOT / "roles/29-live-router/tasks/main.yml").read_text()
    assert "verify_ollama_lanes.py" in role
    assert "--goal-judge-model" in role
    assert "config/desired/manager/config.yaml" in role
    assert "auxiliary" in role
    assert "when: (hermes_home + '/profiles/manager/config.yaml') is exists" not in role
