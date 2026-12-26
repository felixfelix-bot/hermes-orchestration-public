"""t_7870ceb8 regression: role 60's sysctl-cleanup loop must iterate a LIST.

The 2026-10-09 fix declared ``node_reclaim_sysctl_cleanup`` as a comma-separated
*string* in inventory.ini, but the removal task looped over the raw variable,
so the converge died on 2026-10-10 with::

    TASK [60-node-reclaim : Remove stray hand-edited sysctl files ...]
    [ERROR]: The `loop` value must resolve to a 'list', not 'str'.

scripts/deploy.sh's check-first gate caught it (rc=2, "not applying"), i.e. the
merged fix was dead on arrival for the very host it targeted.

This test EVALUATES the task's loop expression instead of grepping for the
variable name. That distinction is the whole point: the sibling assertion in
tests/test_host_swapchurn.py (``"node_reclaim_sysctl_cleanup" in t``) stayed
green the entire time the role could not converge, because a text-presence
assertion cannot see a type error.
"""

from pathlib import Path

import yaml
from jinja2 import Environment

ROOT = Path(__file__).resolve().parent.parent
TASKS = ROOT / "roles/60-node-reclaim/tasks/main.yml"
INVENTORY = ROOT / "inventory.ini"


def _inventory_host(host: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in INVENTORY.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "[")):
            continue
        parts = line.split()
        if parts and parts[0] == host:
            for kv in parts[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    out[k] = v
    return out


def _cleanup_task() -> dict:
    tasks = yaml.safe_load(TASKS.read_text())
    for task in tasks:
        if str(task.get("name", "")).startswith("Remove stray hand-edited sysctl"):
            return task
    raise AssertionError("cleanup task not found in roles/60-node-reclaim/tasks/main.yml")


def _resolve_loop(vars_: dict) -> object:
    """Render the task's loop expression the way ansible would, then parse it."""
    expr = _cleanup_task()["loop"]  # a Jinja template string, e.g. "{{ ... }}"
    rendered = Environment().from_string(expr).render(**vars_)
    return yaml.safe_load(rendered)


def test_cleanup_loop_resolves_to_a_list_for_the_declared_inventory_value():
    declared = _inventory_host("node-a")["node_reclaim_sysctl_cleanup"]
    resolved = _resolve_loop({"node_reclaim_sysctl_cleanup": declared})
    assert isinstance(resolved, list), (
        "the cleanup loop must resolve to a list for node-a's declared value "
        f"{declared!r}; ansible aborts the play when it resolves to a str"
    )
    assert resolved == ["99-zram-hermes.conf", "99-swappiness.conf"]


def test_cleanup_loop_is_empty_and_safe_when_the_host_declares_nothing():
    """A host that declares no cleanup list must be a no-op, not an error."""
    assert _resolve_loop({}) == []


def test_cleanup_loop_ignores_blank_and_padded_entries():
    resolved = _resolve_loop({"node_reclaim_sysctl_cleanup": " a.conf , ,b.conf "})
    assert resolved == ["a.conf", "b.conf"]
