"""Tests for scripts/fleet/local_llm_verify.sh (2026-11-22).

The capacity-gated local-LLM lane is only "done" when the post-condition has been
read back from the node itself (AGENTS.md gate 6) — never from a PLAY RECAP.
This pins the read-back contract and, importantly, that the verifier fails
CLOSED (non-zero, loud) when the lane is not actually running.
"""
from __future__ import annotations

import os
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/local_llm_verify.sh"


def test_script_exists_and_is_executable():
    assert SCRIPT.exists(), "scripts/fleet/local_llm_verify.sh is missing"
    assert os.access(SCRIPT, os.X_OK), "verifier must be executable"


def test_verifier_pins_the_readback_checks():
    body = SCRIPT.read_text()
    for needle in (
        "systemctl is-active ollama",
        "OLLAMA_VULKAN",
        "/api/ps",
        "size_vram",
        "RESULT: FAIL",
    ):
        assert needle in body, f"verifier is missing the check: {needle}"


def test_verifier_fails_closed_when_ollama_is_absent():
    """No binary -> FAIL, exit 1, and no hanging network calls."""
    env = dict(os.environ, OLLAMA_BIN="/nonexistent/ollama", BACKEND="ollama")
    r = subprocess.run(
        ["bash", str(SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 1
    assert "FAIL" in r.stdout
    assert "RESULT: FAIL" in r.stdout


def test_verifier_never_mutates():
    """Read-back only: no installs, no pulls, no restarts."""
    body = SCRIPT.read_text()
    for forbidden in ("ollama pull", "systemctl restart", "apt-get install", "curl -fsSL"):
        assert forbidden not in body, f"verifier must not mutate: {forbidden}"
