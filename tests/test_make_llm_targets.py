"""Tests for the local-LLM make targets (2026-11-23).

Operator workflow: `sudo make llm-fetch` installs Ollama and pulls the pinned
model (resumable — re-running continues), `make llm-verify` reads residency and
tok/s back from the node. This pins:

* the targets exist, are phony, and default to the right host/model,
* `llm-fetch` is gated AND explicitly skips the residency load (a fetch must not
  put 20 GB in RAM),
* the role exposes the `local-llm-install` / `local-llm-residency` tag split that
  `--skip-tags` depends on.
"""
from __future__ import annotations

import pathlib
import re

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"
ROLE_TASKS = ROOT / "roles/05-local-llm/tasks/main.yml"

TARGETS = ("llm-fetch", "llm-install", "llm-status", "llm-verify", "llm-verify-remote")


def _walk(tasks, inherited=()):
    for task in tasks or []:
        if not isinstance(task, dict):
            continue
        tags = set(inherited) | set(task.get("tags") or [])
        yield task, tags
        for key in ("block", "rescue", "always"):
            if key in task:
                yield from _walk(task[key], tags)


def _target_body(name: str) -> str:
    body = MAKEFILE.read_text()
    after = body.split(f"{name}:", 1)[1]
    return after.split("\n\n", 1)[0]


def test_make_targets_exist():
    body = MAKEFILE.read_text()
    for target in TARGETS:
        assert f"{target}:" in body, f"Makefile is missing target {target}"


def test_make_targets_are_phony():
    first = MAKEFILE.read_text().splitlines()[0]
    assert first.lstrip().startswith(".PHONY:")
    for target in TARGETS:
        assert target in first, f"{target} missing from .PHONY"


def test_defaults_are_t14_and_the_pinned_model():
    body = MAKEFILE.read_text()
    assert re.search(r"^LLM_HOST\s*\?=\s*t14\s*$", body, re.M)
    assert re.search(r"^LLM_MODEL\s*\?=\s*qwen2\.5-coder-14b\s*$", body, re.M)


def test_fetch_is_gated_and_never_loads_the_model():
    block = _target_body("llm-fetch")
    assert "playbook-local-llm.yml" in block
    for tag in ("local-llm-gate", "local-llm-install", "local-llm-fetch"):
        assert tag in block
    assert "--skip-tags" in block
    assert "local-llm-residency" in block


def test_verify_targets_use_the_readback_verifier():
    for name in ("llm-status", "llm-verify"):
        block = _target_body(name)
        assert "local_llm_verify.sh" in block
    assert "--bench" in _target_body("llm-verify")
    assert "--host" in _target_body("llm-verify-remote")


def test_role_exposes_the_install_residency_tag_split():
    tasks = list(_walk(yaml.safe_load(ROLE_TASKS.read_text())))
    install = [tags for task, tags in tasks if task.get("name") == "Install and configure the pinned model"]
    residency = [tags for task, tags in tasks if task.get("name") == "Load the model and verify residency"]
    assert install, "install block not found"
    assert residency, "residency block not found"
    assert "local-llm-install" in install[0]
    assert "local-llm-residency" in residency[0]


def test_gate_flag_defaults_true_and_is_honoured():
    defaults = yaml.safe_load((ROOT / "roles/05-local-llm/defaults/main.yml").read_text())
    assert defaults["local_llm_require_available_ram"] is True
    assert "local_llm_require_available_ram" in ROLE_TASKS.read_text()


def test_fetch_ignores_available_ram_and_skips_retire():
    """A fetch needs disk, not RAM headroom, and must never mutate the host.

    Live 2026-11-23: `sudo make llm-fetch` was refused at 16.9G available, and
    the untagged full run then hit the retire branch and wrote to /root/.hermes.
    """
    block = _target_body("llm-fetch")
    assert "local_llm_require_available_ram=false" in block
    assert "local-llm-retire" in block


def test_retire_block_is_tagged():
    tasks = list(_walk(yaml.safe_load(ROLE_TASKS.read_text())))
    retire = [tags for task, tags in tasks if task.get("name") == "Retire on-box local LLM"]
    assert retire, "retire block not found"
    assert "local-llm-retire" in retire[0]


def test_paths_derive_from_home_dir_not_env_home():
    """Under sudo, HOME=/root. bot_dir/scripts_dir must follow home_dir (which is
    pinned per host) rather than the process HOME."""
    inv = (ROOT / "inventory.ini").read_text()
    for key in ("bot_dir", "scripts_dir"):
        assert f"{key}={{{{ lookup('env','HOME')" not in inv, f"{key} still reads env HOME"
    bot = next(l for l in inv.splitlines() if l.startswith("bot_dir="))
    scripts = next(l for l in inv.splitlines() if l.startswith("scripts_dir="))
    assert "home_dir" in bot
    assert "home_dir" in scripts
