"""Tests for the local-LLM operator tools (2026-11-24).

Pins the convenience/ops surface added after the coder profile landed:
`make llm-ask`, `make llm-opencode`, `make llm-prune-inkling`, and the
governor-persistence unit.
"""
from __future__ import annotations

import pathlib
import subprocess

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"
ASK = ROOT / "scripts/fleet/local_llm_ask.sh"
OPENCODE = ROOT / "scripts/fleet/local_llm_opencode.py"
LLAMACPP = ROOT / "roles/05-local-llm/tasks/llamacpp.yml"


def test_scripts_exist_and_are_executable():
    for p in (ASK, OPENCODE):
        assert p.exists(), f"{p} missing"
        assert p.stat().st_mode & 0o111, f"{p} not executable"


def test_ask_requires_a_prompt():
    r = subprocess.run(["bash", str(ASK)], capture_output=True, text=True, timeout=20)
    assert r.returncode == 2
    assert "usage" in (r.stdout + r.stderr).lower()


def test_make_targets_exist_and_are_phony():
    body = MAKEFILE.read_text()
    for t in ("llm-ask", "llm-opencode", "llm-prune-inkling", "llm-prune-mmproj"):
        assert f"{t}:" in body, f"missing target {t}"
        assert t in body.splitlines()[0], f"{t} missing from .PHONY"
    assert "local_llm_ask.sh" in body.split("llm-ask:", 1)[1].split("\n\n", 1)[0]
    assert "local_llm_opencode.py" in body.split("llm-opencode:", 1)[1].split("\n\n", 1)[0]
    prune = body.split("llm-prune-inkling:", 1)[1].split("\n\n", 1)[0]
    assert "Inkling-*.gguf" in prune
    mmproj = body.split("llm-prune-mmproj:", 1)[1].split("\n\n", 1)[0]
    assert "mmproj-*.gguf" in mmproj


def test_governor_unit_is_optional_and_per_host():
    d = yaml.safe_load((ROOT / "roles/05-local-llm/defaults/main.yml").read_text())
    assert d["local_llm_cpu_governor"] == ""
    text = LLAMACPP.read_text()
    assert "cpu-governor-local-llm.service" in text
    host = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert host["local_llm_cpu_governor"] == "performance"


def test_opencode_provider_is_pinned():
    import json

    cfg = json.loads((ROOT / "state/opencode/opencode.json").read_text())
    p = cfg["provider"]["localllama"]
    assert p["npm"] == "@ai-sdk/openai-compatible"
    assert p["options"]["baseURL"] == "http://127.0.0.1:8080/v1"
    assert "qwen2.5-coder-14b" in p["models"]
