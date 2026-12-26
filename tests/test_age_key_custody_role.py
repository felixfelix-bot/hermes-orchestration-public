#!/usr/bin/env python3
"""t_849783f2 regression: role 78's share-index guard must survive an INTEGER index.

Measured on node-a (2026-10-11, `playbook-node.yml --limit node-a --check`)::

    [ERROR]: Task failed: A 'when' expression failed:
      The filter plugin 'ansible.builtin.length' failed:
      object of type '_AnsibleTaggedInt' has no len()
    Origin: .../roles/78-age-key-custody/tasks/main.yml:9:3
      19     - age_key_share_index | length > 0
    PLAY RECAP: node-a : ok=181 changed=36 unreachable=0 failed=1 skipped=156
    deploy: ERROR: ansible --check failed (rc=2); not applying

WHY it happens (and why a plain field-presence assertion cannot see it):
``roles/78-age-key-custody/tasks/main.yml`` resolves the index with
``age_key_node_share_index.get(fleet_node | default(''), '')``, and the map is
``{node-a: 1, node-b: 2, node-e: 3, node-f: 4, node-g: 5}`` — **integers**. Since
ansible-core 2.19 the templating engine is *native* (data tagging), so a
single-expression ``set_fact`` whose result is ``1`` becomes an
``_AnsibleTaggedInt``, not the string ``"1"``. ``| length`` on it raises
``has no len()``, and a ``when`` that raises aborts the WHOLE play. A node
*absent* from the map gets ``''`` (a str), evaluates ``len('') == 0`` happily and
is skipped — which is why only node-a/node-b/node-e/node-f/node-g broke, and why the
role looked fine on every VPS node.

The guard must therefore be **type-agnostic**: it may not call ``| length`` on
whatever ``set_fact`` produced. This test renders the role's OWN ``when``
expressions (loaded from the task file, never re-typed here) against

  * an int-mapped node  (``age_key_share_index`` = ``1``, exactly what ansible
    produces today for node-a), and
  * an unmapped node    (``age_key_share_index`` = ``''``, a str),

using ``jinja2.nativetypes.NativeEnvironment`` so the evaluation matches the
native-type engine that produced the defect (a plain ``Environment`` would
stringify ``1`` and hide it).

It also asserts the ``copy`` source still renders the byte-identical filename
``age-share-1`` — the fix must not turn the index into ``1.0`` or ``'1'``.
"""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest
import yaml
from jinja2 import Environment
from jinja2.nativetypes import NativeEnvironment

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles/78-age-key-custody"
TASKS = ROLE / "tasks/main.yml"
DEFAULTS = ROLE / "defaults/main.yml"

# ansible-core >= 2.19 renders a single-expression template to a NATIVE python
# type (int/bool/dict), not to text — that is what turned the index into
# `_AnsibleTaggedInt`. NativeEnvironment reproduces the type conversion.
NATIVE = NativeEnvironment()
TEXT = Environment()

# `when` conditions that gate on the resolved share index.
INDEX_VAR = "age_key_share_index"


def _tasks() -> list[dict]:
    return yaml.safe_load(TASKS.read_text())


def _defaults() -> dict:
    return yaml.safe_load(DEFAULTS.read_text())


def _ctx(index: object) -> dict:
    """Render context for role 78's tasks.

    ``age_key_share_dir`` is pinned to a literal because its role default goes
    through ``lookup('env', 'HOME')``, an ansible-only global. Nothing else is
    overridden: the other vars come from the role's own defaults.
    """
    ctx = dict(_defaults())
    ctx["age_key_share_dir"] = "/share/dir"
    ctx[INDEX_VAR] = index
    return ctx


def _when_conditions(task: dict) -> list[str]:
    when = task.get("when")
    if when is None:
        return []
    return [str(c) for c in (when if isinstance(when, list) else [when])]


def _index_guards() -> list[tuple[str, str]]:
    """Every (task name, condition) in the role whose `when` gates on the index."""
    guards = []
    for task in _tasks():
        if not isinstance(task, dict):
            continue
        for cond in _when_conditions(task):
            if INDEX_VAR in cond:
                guards.append((str(task.get("name", "<unnamed>")), cond))
    return guards


def _evaluate(cond: str, ctx: dict) -> bool:
    """Evaluate a bare `when` expression the way ansible does — or fail loudly.

    A task-level `when` is NOT an output template: it carries no ``{{ }}``, and
    ansible evaluates it as a condition (``{% if <cond> %}True{% else %}False{% endif %}``).
    A naive ``from_string(cond).render()`` would return the *condition text*
    (always truthy) and hide the defect, so wrap it exactly like ansible does.

    An exception here IS the defect (ansible turns it into "A 'when' expression
    failed" and aborts the play), so surface it as an assertion with the
    expression attached instead of an opaque TypeError.
    """
    wrapper = "{% if " + cond + " %}True{% else %}False{% endif %}"
    try:
        rendered = TEXT.from_string(wrapper).render(**ctx)
    except Exception as exc:  # noqa: BLE001 - the raise IS the regression
        raise AssertionError(
            f"`{cond}` raised {type(exc).__name__}: {exc} — an ansible `when` "
            f"must evaluate for any index the role can resolve"
        ) from exc
    return str(rendered).strip() == "True"


def _copy_task() -> dict:
    for task in _tasks():
        if "ansible.builtin.copy" in task:
            return task
    raise AssertionError(f"no copy task in {TASKS}")


# ── the invariant: every index guard evaluates for an INT and for '' ─────────


def test_index_guards_exist_for_both_indexed_tasks():
    """Premise: the role really does gate tasks on the resolved index."""
    assert len(_index_guards()) >= 2, (
        "role 78's file/copy tasks must be gated on the resolved share index; "
        f"found {_index_guards()}"
    )


@pytest.mark.parametrize("index", [1, 2, 5], ids=["node-a-1", "node-b-2", "node-g-5"])
def test_int_mapped_node_guard_evaluates_and_applies(index):
    """THE defect: on a mapped node the index is an int and `| length` aborted the
    whole node playbook in `--check` mode."""
    ctx = _ctx(index)
    for name, cond in _index_guards():
        value = _evaluate(cond, ctx)
        assert value is True, (
            f"task {name!r} is skipped for a mapped node (index={index!r}): "
            f"`{cond}` -> {value!r}"
        )


def test_unmapped_node_guard_evaluates_and_skips():
    """The control: a node absent from the map yields '' and must stay untouched."""
    ctx = _ctx("")
    for name, cond in _index_guards():
        value = _evaluate(cond, ctx)
        assert value is False, (
            f"task {name!r} would run on an unmapped node: `{cond}` -> {value!r}"
        )


def test_custody_toggle_still_gates_every_indexed_task():
    """An index hit must not be enough: the role-level enable stays a condition."""
    ctx = _ctx(1)
    ctx["age_key_custody_enabled"] = False
    for name, _ in _index_guards():
        task = next(t for t in _tasks() if str(t.get("name")) == name)
        conds = _when_conditions(task)
        assert any(_evaluate(c, ctx) is False for c in conds), (
            f"task {name!r} would run with age_key_custody_enabled=false"
        )


# ── the resolved fact itself: the pipeline really does yield an int today ────


def test_set_fact_resolution_is_native_and_the_guard_survives_it():
    """Drive the role's OWN set_fact template through the native engine.

    Documents why the guard has to be type-agnostic (the resolved value for a
    mapped node is an ``int``) and proves the guard accepts what the role
    actually produces — end to end, without re-typing the role's expression.
    """
    set_task = next(
        t for t in _tasks() if INDEX_VAR in str(t.get("ansible.builtin.set_fact", ""))
    )
    template = str(set_task["ansible.builtin.set_fact"][INDEX_VAR])
    mapped = _defaults()["age_key_node_share_index"]

    ctx = {"age_key_node_share_index": mapped}

    node-a = NATIVE.from_string(template).render(fleet_node="node-a", **ctx)
    assert node-a == 1 and not isinstance(node-a, str), (
        "premise: a mapped node resolves to an int under the native engine "
        f"(got {node-a!r}, {type(node-a).__name__}) — this is what made "
        "`| length` raise"
    )
    unmapped = NATIVE.from_string(template).render(fleet_node="node-c", **ctx)
    assert unmapped == "", f"an unmapped node must resolve to '' (got {unmapped!r})"

    for index in (node-a, unmapped):
        for name, cond in _index_guards():
            _evaluate(cond, _ctx(index))  # must not raise for either shape


# ── the copy source must not change shape ───────────────────────────────────


def test_copy_source_renders_the_same_share_filename_for_an_int_index():
    """`age-share-{{ age_key_share_index }}` must stay `age-share-1` — not
    `'1'`, not `1.0`."""
    src = _copy_task()["ansible.builtin.copy"]["src"]
    assert TEXT.from_string(src).render(**_ctx(1)) == "/share/dir/age-share-1"
    assert TEXT.from_string(src).render(**_ctx(5)) == "/share/dir/age-share-5"


def test_node-a_is_still_mapped_to_share_one():
    """The concrete node from the failure report must stay in the map."""
    mapping = _defaults()["age_key_node_share_index"]
    assert mapping.get("node-a") == 1
    assert set(mapping) == {"node-a", "node-b", "node-e", "node-f", "node-g"}


# ── the executable gate (scripts/fleet/age_key_custody_guard_check.py) ───────


def _gate():
    """Load the fleet gate script so this suite pins the artifact that SHIPS.

    The gate is the durable, executable form of this invariant (exit 0 ok /
    1 finding / 2 void); it must stay wired to the role, not drift into a
    second, divergent re-implementation.
    """
    path = ROOT / "scripts/fleet/age_key_custody_guard_check.py"
    spec = importlib.util.spec_from_file_location("age_key_custody_guard_check", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_executable_gate_passes_on_the_shipped_role():
    assert _gate().violations(ROLE) == []


def test_executable_gate_is_red_on_the_prefix_guard_shape(tmp_path):
    """A gate that cannot go red is not a gate: rebuild the role with the
    PRE-FIX guard and require the gate to report it, in the ansible error class."""
    bad = tmp_path / "78-age-key-custody"
    (bad / "tasks").mkdir(parents=True)
    (bad / "defaults").mkdir()
    shutil.copy(DEFAULTS, bad / "defaults/main.yml")
    text = TASKS.read_text().replace(
        "age_key_share_index | string | length > 0", "age_key_share_index | length > 0"
    )
    assert text != TASKS.read_text(), "guard shape changed — update this test"
    (bad / "tasks/main.yml").write_text(text)

    findings = _gate().violations(bad)
    assert findings, "the gate did not find the very defect it exists for"
    assert all("has no len()" in f for f in findings), findings
