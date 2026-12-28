#!/usr/bin/env python3
"""t_e1af342f regression: role 60's systemd drop-in copies need their parent
directory created FIRST.

Measured on node-a (2026-10-10, converge of PR #513 / 177c308c)::

    TASK [60-node-reclaim : Re-assert swappiness after zram-config starts (provider parity)]
    fatal: [node-a]: FAILED! => {"changed": false, "checksum": "9480a0d5…",
      "msg": "Destination directory /etc/systemd/system/zram-config.service.d does not exist"}
    PLAY RECAP: ok=5 changed=2 failed=1

``ansible.builtin.copy`` does not create parent directories, so the play aborted
BEFORE its own drift-gate task ("Verify the declared swappiness is the live one")
could run — the role could not self-verify, every real drift stayed silent, and
``scripts/deploy.sh`` reported the node converge as failed (rc=2). The same latent
bug sat on the zramswap path (``/etc/systemd/system/zramswap.service.d/``); it only
stayed invisible on node-a because that host runs the ``zram-config`` provider.

This test follows the pattern of ``tests/test_node_reclaim_cleanup_loop.py``:
it EVALUATES the task set — order and ``when``-conditions — instead of grepping
for a path string. ``tests/test_host_swapchurn.py::test_node_reclaim_handles_zram_config_provider``
stayed green the whole time the role could not converge, because a text-presence
assertion cannot see a missing directory-creation task.
"""
from __future__ import annotations

import posixpath
from pathlib import Path

import yaml
from jinja2 import Environment

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "roles/60-node-reclaim/tasks/main.yml"

# Directories that exist on any Debian/Ubuntu host (or are shipped by the
# package): a copy into one of these needs no directory task of its own.
ALWAYS_PRESENT = {"/etc", "/etc/sysctl.d", "/etc/default"}

ENV = Environment()


def _tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def _render(expr: object, ctx: dict) -> str:
    """Render a Jinja template string the way ansible would."""
    return ENV.from_string(str(expr)).render(**ctx)


def _truthy(rendered: str) -> bool:
    """Ansible evaluates a rendered ``when`` expression: 'False'/'0'/'' is false."""
    return rendered.strip().lower() not in ("", "false", "0", "none")


def _applies(task: dict, ctx: dict) -> bool:
    when = task.get("when")
    if when is None:
        return True
    conds = when if isinstance(when, list) else [when]
    return all(_truthy(_render(c, ctx)) for c in conds)


def _module(task: dict) -> str | None:
    for key in task:
        if key.startswith("ansible.builtin.") or key in ("copy", "file", "command", "shell"):
            return key.rsplit(".", 1)[-1]
    return None


def _simulate(ctx: dict) -> list[dict]:
    """Walk the task file in order; return the copies whose parent dir is missing.

    ``created`` is seeded with the OS-present directories and grows as
    ``file: state=directory`` tasks apply, exactly like an ansible run would.
    """
    created = set(ALWAYS_PRESENT)
    violations: list[dict] = []
    for idx, task in enumerate(_tasks()):
        if not isinstance(task, dict):
            continue
        name = str(task.get("name", f"<task {idx}>"))
        mod = _module(task)
        applies = _applies(task, ctx)
        if mod == "file" and applies and task.get("loop") is None:
            args = task["ansible.builtin.file"]
            if args.get("state") == "directory":
                created.add(_render(args["path"], ctx))
        elif mod == "copy" and applies:
            dest = _render(task["ansible.builtin.copy"]["dest"], ctx)
            parent = posixpath.dirname(dest)
            if parent not in created:
                violations.append({"task": name, "dest": dest, "missing_dir": parent})
    return violations


def _copy_task(needle: str) -> dict:
    for task in _tasks():
        if needle in str(task.get("name", "")):
            return task
    raise AssertionError(f"no task named like {needle!r} in {TASKS}")


# ── the invariant: every copy's parent directory exists by the time it runs ──

def test_zram_config_host_creates_the_dropin_dir_before_the_copy():
    """The exact defect: on a zram-config host (node-a) the provider-parity
    copy aborted the play because nothing had created its drop-in directory."""
    ctx = {"zramswap_package_only": "zram-config", "node_reclaim_swappiness": 100}
    violations = _simulate(ctx)
    assert violations == [], (
        "a copy runs before its parent directory is created: " + repr(violations)
    )


def test_zramswap_host_creates_the_dropin_dir_before_the_copy():
    """The same latent bug on the other provider — invisible on node-a only
    because that host runs zram-config."""
    ctx = {"zramswap_package_only": "zramswap", "node_reclaim_swappiness": 100}
    assert _simulate(ctx) == []


def test_role_is_a_noop_when_swappiness_is_the_default_and_creates_nothing():
    """Swappiness 60 => the whole zram block must stay inert on any provider."""
    for provider in ("zramswap", "zram-config"):
        assert _simulate({"zramswap_package_only": provider}) == []


# ── the directory tasks themselves: real, guarded, and 0755 root ─────────────

def test_dropin_directories_are_declared_as_directories():
    dirs = {}
    for task in _tasks():
        if _module(task) == "file" and "service.d" in str(task):
            args = task["ansible.builtin.file"]
            if args.get("state") == "directory":
                dirs[args["path"]] = args
    expected = {"/etc/systemd/system/zramswap.service.d",
                "/etc/systemd/system/zram-config.service.d"}
    assert expected <= set(dirs), (
        f"role 60 must create both provider drop-in directories; found {sorted(dirs)}"
    )
    for path, args in dirs.items():
        assert args.get("mode") == "0755", f"{path} must be 0755 (got {args.get('mode')!r})"
        assert args.get("owner") == "root" and args.get("group") == "root", path


def test_directory_task_is_guarded_at_least_as_tightly_as_its_copy():
    """If the copy applies in a context, the directory task must apply too —
    otherwise the play aborts exactly as it did on node-a."""
    for provider, needle in (("zramswap", "after zramswap starts"),
                             ("zram-config", "after zram-config starts")):
        copy = _copy_task(needle)
        dest_dir = posixpath.dirname(copy["ansible.builtin.copy"]["dest"])
        guard = None
        for task in _tasks():
            if (_module(task) == "file"
                    and str(task.get("name", "")).endswith("directory exists")
                    and task.get("ansible.builtin.file", {}).get("path") == dest_dir):
                guard = task
                break
        assert guard is not None, f"no directory task for {dest_dir} (provider {provider})"
        ctx = {"zramswap_package_only": provider, "node_reclaim_swappiness": 100}
        assert _applies(copy, ctx), "premise: the copy must apply in this context"
        assert _applies(guard, ctx), (
            f"the copy for {provider} applies but its directory task does not — "
            "an unguarded copy into a missing directory aborts the play"
        )


def test_dropin_destinations_are_the_two_provider_units():
    dests = {task["ansible.builtin.copy"]["dest"] for task in _tasks()
             if _module(task) == "copy" and "service.d" in task["ansible.builtin.copy"]["dest"]}
    assert dests == {"/etc/systemd/system/zramswap.service.d/10-swappiness.conf",
                     "/etc/systemd/system/zram-config.service.d/10-swappiness.conf"}
