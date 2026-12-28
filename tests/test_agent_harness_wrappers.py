#!/usr/bin/env python3
"""Tests for hermes-opencode / hermes-pi wrappers, configs, agent and role."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
OC_WRAPPER = ROOT / "state/manager/scripts/hermes_opencode.py"
PI_WRAPPER = ROOT / "state/manager/scripts/hermes_pi.py"
AGENT = ROOT / "state/opencode/agents/fleet-worker.md"
ROLE = ROOT / "roles/96-driving-harness"
PLAYBOOK = (ROOT / "playbook-driving-harness.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()


def _fake_bin(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_opencode_wrapper_pins_model_agent_workdir_and_log(tmp_path):
    fake = _fake_bin(tmp_path / "opencode", """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:]}))
""")
    res = subprocess.run([sys.executable, str(OC_WRAPPER), "--workdir", str(tmp_path),
                          "--timeout", "10", "--log", str(tmp_path / "oc.log"), "--",
                          "fix the bug"], capture_output=True, text=True,
                         env={**os.environ, "HERMES_OPENCODE_BIN": str(fake)})
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    assert payload["cwd"] == str(tmp_path)
    argv = payload["argv"]
    assert "run" in argv and "--model" in argv and "zaiproxy/tier/fleet-3" in argv
    assert "--agent" in argv and "fleet-worker" in argv
    assert argv[-1] == "fix the bug"
    assert "fix the bug" in (tmp_path / "oc.log").read_text()


def test_opencode_wrapper_timeout_returns_124(tmp_path):
    fake = _fake_bin(tmp_path / "opencode", "#!/bin/sh\nsleep 5\n")
    res = subprocess.run([sys.executable, str(OC_WRAPPER), "--workdir", str(tmp_path),
                          "--timeout", "1", "--", "slow"], capture_output=True, text=True,
                         env={**os.environ, "HERMES_OPENCODE_BIN": str(fake)})
    assert res.returncode == 124 and "timed out" in res.stderr


def test_pi_wrapper_uses_flat_router_flags_and_timeout(tmp_path):
    node = _fake_bin(tmp_path / "node", "#!/bin/sh\necho v22.14.0\n")
    fake = _fake_bin(tmp_path / "pi", """#!/usr/bin/env python3
import json, os, sys
print(json.dumps({"argv": sys.argv[1:], "path_head": os.environ["PATH"].split(":")[0]}))
""")
    res = subprocess.run([sys.executable, str(PI_WRAPPER), "--workdir", str(tmp_path),
                          "--timeout", "10", "--", "fix the bug"], capture_output=True, text=True,
                         env={**os.environ, "HERMES_PI_BIN": str(fake), "HERMES_PI_NODE": str(node)})
    assert res.returncode == 0, res.stderr
    payload = json.loads(res.stdout)
    argv = payload["argv"]
    assert "--print" in argv and "--provider" in argv and "flat-router" in argv
    assert "--model" in argv and "tier/fleet-3" in argv
    assert "--no-extensions" in argv and "--no-skills" in argv and "--no-context-files" in argv
    assert argv[-1] == "fix the bug"
    assert payload["path_head"] == str(tmp_path)

    slow = _fake_bin(tmp_path / "pi-slow", "#!/bin/sh\nsleep 5\n")
    r2 = subprocess.run([sys.executable, str(PI_WRAPPER), "--workdir", str(tmp_path),
                         "--timeout", "1", "--", "slow"], capture_output=True, text=True,
                        env={**os.environ, "HERMES_PI_BIN": str(slow), "HERMES_PI_NODE": str(node)})
    assert r2.returncode == 124


def test_pi_config_and_wrapper_have_no_upstream_secrets():
    models = json.loads((ROOT / "state/pi/agent/models.json").read_text())
    prov = models["providers"]["flat-router"]
    assert prov["baseUrl"] == "http://127.0.0.1:9099"
    assert prov["apiKey"] == "zaiproxy"
    ids = {m["id"] for m in prov["models"]}
    assert "tier/fleet-3" in ids and "tier/manager-min" in ids
    settings = json.loads((ROOT / "state/pi/agent/settings.json").read_text())
    assert settings["defaultProvider"] == "flat-router"
    assert settings["defaultModel"] == "tier/fleet-3"
    # No provider key material anywhere in the versioned config.
    raw = (ROOT / "state/pi/agent/models.json").read_text() + (ROOT / "state/pi/agent/settings.json").read_text()
    assert "sk-" not in raw and "apiKeys" not in raw


def test_opencode_agent_schema_is_valid_permission_mapping():
    text = AGENT.read_text()
    assert text.startswith("---\n")
    fm = yaml.safe_load(text.split("---", 2)[1])
    assert fm["mode"] == "primary"
    assert isinstance(fm["permission"], dict)
    assert fm["permission"]["webfetch"] == "deny"
    body = text.lower()
    assert "never commit or print secrets" in body
    assert "at most 8 short lines" in body


def test_role_installs_wrappers_pi_config_and_policy():
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert defaults["pi_version"] == "0.67.68"
    tasks = (ROLE / "tasks/main.yml").read_text()
    for needle in ("hermes-opencode", "hermes-pi", "apply_driving_config.py",
                   "ab_harness.py", "fleet-worker.md", "@mariozechner/pi-coding-agent",
                   "state/pi/agent/", "state/manager/SOUL.md",
                   "autonomous-ai-agents", "--check", "Node >= 20.6"):
        assert needle in tasks, needle
    # Node guard must actually test the major version, not merely find a binary.
    assert "process.versions.node.split" in tasks


def test_role_wired_into_focused_playbook_and_driving_group():
    assert "96-driving-harness" in PLAYBOOK
    assert "97-discord-platform" in PLAYBOOK
    assert "hosts: driving_nodes" in PLAYBOOK
    assert "[driving_nodes]" in INVENTORY
    section = INVENTORY.split("[driving_nodes]", 1)[1].split("[", 1)[0]
    hosts = [l.split()[0] for l in section.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    assert hosts == ["node-f"]


def test_skills_and_soul_policy_updated_for_both_harnesses():
    oc = (ROOT / "state/manager/skills/autonomous-ai-agents/opencode/SKILL.md").read_text()
    pi = (ROOT / "state/manager/skills/autonomous-ai-agents/pi/SKILL.md").read_text()
    assert "hermes-opencode" in oc and "hermes-pi" in oc
    assert "MIGRATION NOTICE (2026-06-25)" not in oc
    assert "hermes-pi" in pi and "flat" in pi.lower()
