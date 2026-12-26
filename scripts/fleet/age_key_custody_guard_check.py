#!/usr/bin/env python3
"""Pure gate: role 78's age-key share-index guard must survive an INTEGER index.

Origin defect (t_849783f2, measured on node-a 2026-10-11)::

    [ERROR]: Task failed: A 'when' expression failed:
      The filter plugin 'ansible.builtin.length' failed:
      object of type '_AnsibleTaggedInt' has no len()
    Origin: .../roles/78-age-key-custody/tasks/main.yml:19:7
      19     - age_key_share_index | length > 0
    PLAY RECAP: node-a : ok=181 changed=0 unreachable=0 failed=1 skipped=156
    deploy: ERROR: ansible --check failed (rc=2); not applying

``roles/78-age-key-custody/tasks/main.yml`` resolves the index with
``age_key_node_share_index.get(fleet_node | default(''), '')`` over a map of
**integers** (``{node-a: 1, node-b: 2, node-e: 3, node-f: 4, node-g: 5}``). Since
ansible-core 2.19 the templating engine is *native*, so a single-expression
``set_fact`` resolves to an ``_AnsibleTaggedInt`` — and ``| length`` on an int
raises. A ``when`` that raises **aborts the whole play**, not just the task, so
one int-mapped node made `playbook-node.yml --check` unpassable on that node.
A node ABSENT from the map gets ``''`` (a str), passes ``len('') == 0`` and is
skipped — which is why only the five local nodes broke.

WHY A SEPARATE GATE (not only a pytest assertion): the invariant is a *type*
invariant about a value produced by ansible's own engine, and it belongs to the
role file, not to a test. This script is pure/offline (stdlib + PyYAML + jinja2,
no network, no ansible run), renders the role's OWN ``when`` expressions — never
re-typed here — and is cheap enough to wire into any converge gate.

Exit codes::

    0   guard is type-agnostic: every index guard evaluates for an int AND for ''
    1   FINDING: the guard raises (or silently skips) for a shape the role can
        actually resolve — the defective `| length`-on-int shape
    2   VOID: could not evaluate (missing jinja2/PyYAML, unparseable role, or the
        role no longer gates any task on the index) — a gate that cannot see the
        invariant must never report a silent pass
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

INDEX_VAR = "age_key_share_index"
EXIT_FINDING = 1
EXIT_VOID = 2


def _void(msg: str) -> "NoReturn":
    """A gate that cannot SEE the invariant must not report a silent pass."""
    print(f"VOID: {msg}", file=sys.stderr)
    raise SystemExit(EXIT_VOID)


def _load(role_dir: Path):
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - environment, not code
        _void(f"PyYAML unavailable ({exc}); cannot read the role")
    try:
        import jinja2
    except ImportError as exc:
        _void(
            f"jinja2 unavailable ({exc}); cannot render the role's `when` "
            "expressions. On this box: "
            "uv pip install --python $(command -v python3) --break-system-packages jinja2"
        )
    tasks_f = role_dir / "tasks/main.yml"
    defaults_f = role_dir / "defaults/main.yml"
    for f in (tasks_f, defaults_f):
        if not f.is_file():
            _void(f"{f} missing — not a role dir?")
    tasks = yaml.safe_load(tasks_f.read_text())
    defaults = yaml.safe_load(defaults_f.read_text())
    if not isinstance(tasks, list):
        _void(f"{tasks_f} did not parse to a task list")
    return tasks, defaults, jinja2


def _conditions(tasks: list) -> list[tuple[str, str]]:
    """Every (task name, condition) whose `when` gates on the resolved index."""
    out = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        when = task.get("when")
        if when is None:
            continue
        for cond in (when if isinstance(when, list) else [when]):
            cond = str(cond)
            if INDEX_VAR in cond:
                out.append((str(task.get("name", "<unnamed>")), cond))
    return out


def _evaluate(cond: str, ctx: dict, jinja2) -> tuple[bool | None, str | None]:
    """Evaluate a bare `when` exactly the way ansible does.

    A task-level `when` carries no ``{{ }}``: ansible evaluates it as a
    CONDITION. Wrapping in ``{% if %}`` (rather than ``from_string(cond).render()``,
    which would return the condition text — always truthy) is what makes a raise
    visible. Returns (verdict, error).
    """
    env = jinja2.Environment()
    wrapper = "{% if " + cond + " %}True{% else %}False{% endif %}"
    try:
        rendered = env.from_string(wrapper).render(**ctx)
    except Exception as exc:  # noqa: BLE001 - the raise IS the regression
        return None, f"{type(exc).__name__}: {exc}"
    return str(rendered).strip() == "True", None


def violations(role_dir: Path | str) -> list[str]:
    """Findings for ``role_dir``. Empty list == the guard is int-safe."""
    role_dir = Path(role_dir)
    tasks, defaults, jinja2 = _load(role_dir)
    guards = _conditions(tasks)
    if not guards:
        _void(
            f"no `when` in {role_dir}/tasks/main.yml gates on {INDEX_VAR} — "
            "the invariant this gate asserts no longer exists; re-scope the gate"
        )
    # A mapped node resolves to an int (see the module docstring); an unmapped
    # node resolves to '' (a str). Both shapes are reachable in production.
    shapes = {"int-mapped": 1, "unmapped": ""}
    expected = {"int-mapped": True, "unmapped": False}
    findings = []
    for shape, index in shapes.items():
        ctx = {INDEX_VAR: index, "age_key_custody_enabled": True}
        ctx.setdefault("age_key_share_dir", "/share/dir")
        ctx.update({k: v for k, v in defaults.items() if k not in ctx})
        ctx[INDEX_VAR] = index
        for name, cond in guards:
            verdict, error = _evaluate(cond, ctx, jinja2)
            if error is not None:
                findings.append(
                    f"{shape} (index={index!r}): task {name!r} guard `{cond}` "
                    f"RAISED {error} — an ansible `when` that raises aborts the "
                    f"WHOLE play"
                )
            elif verdict is not expected[shape]:
                findings.append(
                    f"{shape} (index={index!r}): task {name!r} guard `{cond}` -> "
                    f"{verdict} (expected {expected[shape]})"
                )
    return findings


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--role-dir",
        default=str(Path(__file__).resolve().parents[2] / "roles/78-age-key-custody"),
        help="path to the 78-age-key-custody role (default: this repo's)",
    )
    args = ap.parse_args(argv[1:])
    findings = violations(args.role_dir)
    if findings:
        print("FINDING: age-key share-index guard is not type-agnostic")
        for f in findings:
            print(f"  - {f}")
        return EXIT_FINDING
    print(f"ok: {args.role_dir} share-index guard evaluates for int and '' indices")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
