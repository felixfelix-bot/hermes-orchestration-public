#!/usr/bin/env python3
"""Contract tests for roles/59-dispatch-health — the opt-in cross-node claim guard.

Operator decision 2026-10-02 (D-174): the cross-node dispatch-claim guard must
be OFF until the agent-side fix is deployed. With `KANBAN_SPAWN_CLAIM_CMD` set,
`hermes_cli/kanban_db.py:_cross_node_claim_allows` raises
`TypeError: replace() argument 2 must be str, not None` (the dispatcher calls it
with `board=None`), so every dispatch tick claims a card and then dies before
spawning it — the board starves. The DB already serialises claims, so the guard
is a courtesy check and must not be armed by default.

These tests pin the rendered gateway drop-in both ways. They are the RED proof:
while the drop-in's `KANBAN_SPAWN_CLAIM_CMD` Environment line is emitted
unconditionally, `test_guard_off_omits_claim_line` fails.

The renderer prefers real jinja2 (what Ansible uses); this repo's default
interpreter has no jinja2, so a dependency-free line-wise renderer covers the
constructs this file uses (block `if`/`endif` tags on their own lines plus
`{{ var | default(x) | bool }}`). If jinja2 is absent and the template grows a
construct the fallback does not understand, the fallback fails loudly rather
than silently passing.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "59-dispatch-health"
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
CLAIM_CONF = "10-fleet-claim.conf"
CLAIM_VAR = "KANBAN_SPAWN_CLAIM_CMD"

# role context: enough to render the drop-in with `gather_facts: false`
BASE_VARS = {
    "fleet_node": "node-a",
    "inventory_hostname": "node-a",
    "hermes_home": "/home/fleet/.hermes",
}

_CONTROL = re.compile(r"^\s*\{%-?\s*(if|elif|else|endif)\b(.*?)%\}\s*$")
_EXPR = re.compile(r"\{\{(.*?)\}\}")


def _task(fragment: str) -> dict:
    for task in TASKS:
        if isinstance(task, dict) and fragment.lower() in (task.get("name") or "").lower():
            return task
    raise AssertionError(f"no task matching {fragment!r}")


def _claim_dropin_task() -> dict:
    """The copy task that writes the gateway claim drop-in (located by dest)."""
    for task in TASKS:
        if not isinstance(task, dict):
            continue
        copy = task.get("copy") or task.get("ansible.builtin.copy")
        if isinstance(copy, dict) and CLAIM_CONF in str(copy.get("dest", "")):
            return task
    raise AssertionError(f"no copy task writing {CLAIM_CONF}")


def _strip_filters(expr: str):
    parts = [p.strip() for p in expr.split("|")]
    return parts[0], parts[1:]


def _eval_expr(expr: str, variables: dict):
    name, filters = _strip_filters(expr)
    value = variables.get(name, _MISSING)
    for filt in filters:
        if filt.startswith("default("):
            if value is _MISSING:
                arg = filt[len("default("):-1].strip()
                if arg in ("true", "True"):
                    value = True
                elif arg in ("false", "False"):
                    value = False
                elif arg in variables:
                    value = variables[arg]
                else:
                    value = arg.strip("'\"")
        elif filt == "bool":
            value = _truth(value)
        else:  # pragma: no cover - only our own constructs are used
            raise AssertionError(f"unsupported filter {filt!r} in {expr!r}")
    return "" if value is _MISSING else value


class _Missing:
    pass


_MISSING = _Missing()


def _truth(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _render_without_jinja2(text: str, variables: dict) -> str:
    out, stack = [], []
    for line in text.split("\n"):
        m = _CONTROL.match(line)
        if m:
            kind, rest = m.group(1), m.group(2).strip()
            if kind in ("if", "elif"):
                stack.append(_truth(_eval_expr(rest, variables)))
            elif kind == "else":
                stack[-1] = not stack[-1]
            elif kind == "endif":
                stack.pop()
            continue
        if all(stack):
            out.append(_EXPR.sub(lambda mm: str(_eval_expr(mm.group(1), variables)), line))
    assert "{{" not in "\n".join(out)
    return "\n".join(out)


def render(text: str, variables: dict) -> str:
    try:
        import jinja2  # type: ignore
    except ModuleNotFoundError:  # this repo's default interpreter has no jinja2
        return _render_without_jinja2(text, variables)
    env = jinja2.Environment()
    env.filters["bool"] = _truth
    return env.from_string(text).render(**variables)


def _render_claim_conf(guard: bool, **overrides) -> str:
    variables = dict(BASE_VARS)
    variables["fleet_dispatch_claim_guard"] = guard
    variables.update(overrides)
    return render(_claim_dropin_task()["copy"]["content"], variables)


# --------------------------------------------------------------------------- #
# the guard is opt-in and OFF by default
# --------------------------------------------------------------------------- #
def test_guard_defaults_to_off():
    defaults_path = ROLE / "defaults" / "main.yml"
    assert defaults_path.is_file(), "role must ship defaults/main.yml with the flag"
    defaults = yaml.safe_load(defaults_path.read_text())
    assert defaults.get("fleet_dispatch_claim_guard") is False


def test_guard_off_omits_claim_line():
    rendered = _render_claim_conf(guard=False)
    assert CLAIM_VAR not in rendered, (
        "the cross-node claim env must be ABSENT when fleet_dispatch_claim_guard"
        " is false (it wedges dispatch: TypeError(board=None))"
    )
    assert "kanban_git.py claim" not in rendered


def test_guard_on_includes_claim_line():
    rendered = _render_claim_conf(guard=True, fleet_node="node-b")
    assert CLAIM_VAR in rendered
    assert "kanban_git.py claim" in rendered
    assert "--node node-b" in rendered


def test_fleet_node_is_unconditional():
    for guard in (False, True):
        rendered = _render_claim_conf(guard=guard, fleet_node="node-f")
        assert 'Environment="FLEET_NODE=node-f"' in rendered, (
            "FLEET_NODE must be set on every node regardless of the claim guard"
        )


# --------------------------------------------------------------------------- #
# the drop-in still drives daemon_reload + the opt-out-able restart
# --------------------------------------------------------------------------- #
def test_daemon_reload_and_restart_still_track_the_dropin():
    dropin = _claim_dropin_task()
    assert dropin.get("register") == "gw_dropin"

    reload_task = _task("reload user systemd")
    assert reload_task["when"] == "gw_dropin.changed"
    assert reload_task["systemd"]["daemon_reload"] is True

    restart_task = _task("restart gateway")
    when = restart_task["when"]
    assert "gw_dropin.changed" in when
    assert "dispatch_restart_gateway" in when, (
        "the gateway restart must stay opt-out-able (dispatch_restart_gateway=false)"
    )


# --------------------------------------------------------------------------- #
# documentation + the per-node override path
# --------------------------------------------------------------------------- #
def test_readme_documents_the_guard_and_the_override_path():
    readme_path = ROLE / "README.md"
    assert readme_path.is_file(), "role must ship a README.md"
    readme = readme_path.read_text()
    assert "fleet_dispatch_claim_guard" in readme
    assert "KANBAN_SPAWN_CLAIM_CMD" in readme
    assert "D-174" in readme
    # re-enable path: one flag, per node via inventory/group_vars
    assert "inventory" in readme.lower() or "group_vars" in readme.lower()


def test_decisions_records_the_guard_default_off():
    decisions = (ROOT / "DECISIONS.md").read_text()
    assert "D-174" in decisions
    assert "fleet_dispatch_claim_guard" in decisions


# --------------------------------------------------------------------------- #
# crash wrapper is vendored + installed (was live-only; node-f was missing it)
# --------------------------------------------------------------------------- #
def test_crash_wrapper_is_vendored_and_installed():
    assert (ROOT / "scripts" / "fleet" / "kanban-crash-wrapper.sh").is_file()
    src = (ROLE / "tasks" / "main.yml").read_text()
    assert "Install kanban crash wrapper" in src
    assert "scripts/fleet/kanban-crash-wrapper.sh" in src
    assert "kanban-crash-wrapper.sh" in src
