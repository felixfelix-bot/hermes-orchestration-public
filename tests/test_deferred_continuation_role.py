"""Role 59 must arm a per-profile deferred-continuation tick.

The invariant these assertions defend: a `defer`/`batch` card is only released
by `urgency_gate.py tick`, and a continuation receipt is only accepted when the
*calling* profile's own cron store holds an armed job whose script invokes that
tick (see `urgency_gate.verify_tick_job`). So the role must

  * install the tick wrapper and the registry helper into
    ``{{ hermes_home }}/scripts`` — cron resolves a relative ``script:`` under
    the scripts dir of the home that OWNS the job, and `urgency_gate` imports
    `deferred_continuation` next to itself;
  * register the job into ``{{ hermes_home }}`` (the node's own profile), not
    ``{{ cron_hermes_home }}``. On node-a those differ, and a job in the
    manager store would arm nothing for a default-profile receipt — while
    writing another profile's store from a default-profile converge is exactly
    the cross-profile write we refuse without explicit authorization.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "59-dispatch-health"
TASKS = ROLE / "tasks" / "main.yml"
WRAPPER = REPO / "scripts" / "fleet" / "urgency-continuation-tick.sh"
GATE = REPO / "scripts" / "fleet" / "urgency_gate.py"

CMD_KEYS = ("script", "command", "shell", "ansible.builtin.script",
            "ansible.builtin.command", "ansible.builtin.shell")
COPY_KEYS = ("copy", "ansible.builtin.copy")


def _walk(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("block", "rescue", "always"):
            if key in node:
                yield from _walk(node[key])


def _tasks():
    return [t for t in _walk(yaml.safe_load(TASKS.read_text())) if isinstance(t, dict)]


def _cmd(task):
    for key in task:
        if key in CMD_KEYS:
            value = task[key]
            if isinstance(value, dict):
                return str(value.get("cmd") or value.get("_raw_params") or value)
            return str(value)
    return ""


def _copies():
    """Every destination a copy task writes, with ``{{ item }}`` resolved."""
    out = []
    for task in _tasks():
        module = next((k for k in task if k in COPY_KEYS), None)
        if not module or not isinstance(task[module], dict):
            continue
        dest = task[module].get("dest")
        if not isinstance(dest, str):
            continue
        dest = dest.replace(" ", "")
        loop = task.get("loop") or []
        if "{{item}}" in dest or "{{ item }}" in dest:
            for item in loop:
                if isinstance(item, str):
                    out.append(dest.replace("{{item}}", item))
                elif isinstance(item, dict) and isinstance(item.get("d"), str):
                    out.append((item["d"] + "/" + str(item.get("f", ""))).replace(" ", ""))
            continue
        out.append(dest)
        for item in loop:
            if isinstance(item, dict) and isinstance(item.get("d"), str):
                out.append((item["d"] + "/" + str(item.get("f", ""))).replace(" ", ""))
    return out


def _registrations():
    return [t for t in _tasks() if "ensure_cron.py" in _cmd(t)]


def test_wrapper_runs_the_gate_tick():
    body = WRAPPER.read_text()
    assert re.search(r"urgency_gate\.py[\"']?\s+tick\b", body), \
        "the wrapper must invoke `urgency_gate.py tick`; a receipt validates on that"
    assert "set -eu" in body


def test_registry_helper_is_installed_next_to_the_gate():
    dests = _copies()
    assert any(d.endswith("/scripts/deferred_continuation.py") for d in dests), \
        "urgency_gate imports deferred_continuation; it must be installed beside it"
    assert any(d.endswith("/scripts/urgency_gate.py") for d in dests)


def test_wrapper_is_installed_into_the_job_owning_home():
    dests = _copies()
    assert any(d == "{{hermes_home}}/scripts/urgency-continuation-tick.sh" for d in dests)


def test_tick_job_is_registered_in_the_default_profile_home():
    regs = [r for r in _registrations() if "--name urgency-continuation-tick" in _cmd(r)]
    assert len(regs) == 1, "exactly one tick registration, or ensure_cron dedupes nothing"
    text = _cmd(regs[0])
    assert "--script urgency-continuation-tick.sh" in text
    assert "--hermes-home{{hermes_home}}" in text.replace(" ", ""), \
        "the job must live in the profile that will register receipts"
    assert "cron_hermes_home" not in text, \
        "registering into manager from a default-profile converge is a cross-profile write"
    assert "--create-if-missing" in text
    assert "--deliver local" in text


def test_tick_job_schedule_is_bounded():
    regs = [r for r in _registrations() if "--name urgency-continuation-tick" in _cmd(r)]
    m = re.search(r"--schedule\s+(['\"]?)(.+?)\1(?=\s+--|\s*$)", _cmd(regs[0]))
    assert m, "schedule must be present"
    expr = m.group(2)
    field = expr.split()[0]
    assert field.startswith("*/"), f"unexpected schedule {expr!r}"
    assert int(field[2:]) <= 15, "a continuation must be rechecked at least every 15 min"
