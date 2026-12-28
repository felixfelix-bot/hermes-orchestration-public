#!/usr/bin/env python3
"""Structural contract for the conda base auto-activation fix (role 00-bootstrap).

Bug (measured on node-a, 2026-10-11): conda-init lives in ~/.bashrc and so
auto-activates the conda `base` env in every INTERACTIVE shell. That silently
flips which `python3` wins on $PATH:

    bash -ic 'command -v python3'            -> /opt/miniconda/bin/python3 (3.13.11)
    bash -ic 'command -v python3'            -> /home/fleet/.local/bin/python3 (3.11.15)

Consequence: a `#!/usr/bin/env python3` script picks a different interpreter AND
a different site-packages tree depending on whose shell launched it, plus a
confusing RequestsDependencyWarning from miniconda's mismatched requests/urllib3.

Fix: role 00-bootstrap sets `auto_activate: false` in ~/.condarc, gated on a real
conda install so conda-less nodes never get a stray ~/.condarc.

These assertions are STRUCTURAL (source contract, no harness). The behavioural
evidence is the executed `--check --diff` run plus the live read-back of ~/.condarc
recorded on the PR — see the commit body / PR description, not this file.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TASKS_PATH = ROOT / "roles" / "00-bootstrap" / "tasks" / "main.yml"
TASKS = yaml.safe_load(TASKS_PATH.read_text())

CONDA_PRESENT_TASK = "Check for a conda install"
DISABLE_TASK = "Disable conda base auto-activation"


def _tasks():
    for item in TASKS or []:
        if isinstance(item, dict):
            yield item


def _task(fragment):
    for item in _tasks():
        if fragment.lower() in (item.get("name") or "").lower():
            return item
    raise AssertionError(f"missing task {fragment!r} in {TASKS_PATH}")


def test_role_file_still_parses_as_a_task_list():
    assert isinstance(TASKS, list) and TASKS, "00-bootstrap/tasks/main.yml must be a non-empty YAML list"
    assert all(isinstance(t, dict) for t in TASKS)


def test_conda_presence_guard_is_a_non_fatal_stat():
    guard = _task(CONDA_PRESENT_TASK)
    stat = guard.get("stat")
    assert stat is not None, "guard task must use the stat module"
    assert stat["path"] == "/opt/miniconda/bin/conda"
    assert guard["register"] == "conda_bin"
    # A conda-less node is not an error: the guard must not fail the play.
    assert guard["failed_when"] is False
    assert "when" not in guard


def test_disable_task_forces_auto_activate_false_in_the_users_condarc():
    task = _task(DISABLE_TASK)
    lineinfile = task["lineinfile"]
    # home_dir is the per-host var in inventory.ini (no target user hardcoded).
    assert lineinfile["path"] == "{{ home_dir }}/.condarc"
    assert lineinfile["line"] == "auto_activate: false"
    assert lineinfile["mode"] == "0644"
    # Create the file when absent (a conda host without a ~/.condarc yet)...
    assert lineinfile["create"] is True
    # ...but ONLY on conda-bearing nodes — never a stray ~/.condarc elsewhere.
    assert task["when"] == "conda_bin.stat.exists"


def test_disable_task_is_idempotent_and_preserves_other_condarc_keys():
    lineinfile = _task(DISABLE_TASK)["lineinfile"]
    # Anchored regexp matches BOTH spellings conda uses for this key so a
    # re-run rewrites in place (ok, not changed) instead of stacking lines.
    assert lineinfile["regexp"] == r"^auto_activate(_base)?:"
    # lineinfile (not blockinfile/replace/copy) keeps unrelated keys such as
    # `channels:` intact.
    module = _task(DISABLE_TASK)
    assert set(module) & {"blockinfile", "replace", "copy", "template", "command"} == set()
    # Writes to the user's own home — must never escalate.
    assert "become" not in module


def test_bootstrap_role_is_wired_into_the_uniform_node_playbook():
    node_pb = (ROOT / "playbook-node.yml").read_text()
    assert "00-bootstrap" in node_pb, "playbook-node.yml must include role 00-bootstrap"
    assert "hosts: hermes" in node_pb
