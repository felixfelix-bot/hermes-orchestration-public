#!/usr/bin/env python3
"""Cron jobs-store contract — card t_e2f5577b (the ``wrong store`` class).

Every cron store consumer (guards, retire/dedupe, cost-hold binding, desired
state, no-agent conversion, the governance systemd unit) must read/write the
store of the home that OWNS the scheduler on that host::

    <cron_hermes_home>/cron/jobs.json      cron_hermes_home = ~/.hermes
                                          (all:vars default; node-b, node-c,
                                          node-d) or the manager PROFILE
                                          home (node-a override)

What broke (2026-09-25, node-b): scripts/fleet/cron_agent_guard.py defaulted to
``~/.hermes/profiles/manager/cron/jobs.json`` — a store that does not exist on
a default-home host — and the cron-governance systemd unit passed the same dead
path explicitly. The HARD "agent crons must be allowlisted" enforcement
therefore audited nothing while reporting success, and the same dead path was
repeated by five role-46 ``--jobs`` arguments (retire, ADR guard, cost-hold
binding, desired state, no-agent conversion). This is the same drift family as
t_d2138f4f (script installs), one layer up: not "where the script lives" but
"which store the scheduler ticks".

The contract is checked statically against BOTH inventory host models, so a
``{{ hermes_home }}`` vs ``{{ cron_hermes_home }}`` confusion cannot hide.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parent.parent
ROLES = REPO / "roles"
UNIT_TEMPLATE = ROLES / "46-cron-dispatcher" / "templates" / "cron-governance.service.j2"
OLD_STATIC_UNIT = REPO / "systemd" / "cron-governance.service"

# Host models mirroring inventory.ini ([all:vars] vs node-a's override).
HOST_MODELS = {
    "default-home host (node-b)": {
        "hermes_home": "/home/op/.hermes",
        "cron_hermes_home": "/home/op/.hermes",
        "bot_dir": "/home/op/.hermes/bot",
        "repo_dir": "/home/op/hermes-orchestration",
    },
    "divergent-home host (node-a)": {
        "hermes_home": "/home/op/.hermes",
        "cron_hermes_home": "/home/op/.hermes/profiles/manager",
        "bot_dir": "/home/op/.hermes/bot",
        "repo_dir": "/home/op/hermes-orchestration",
    },
}


def render(text: str, model: dict) -> str:
    out = re.sub(r"\{\{\s*([\w.]+)\s*\}\}",
                 lambda m: model.get(m.group(1).strip(), "<?>"), text)
    assert "<?>" not in out, f"unresolved variable in: {out}"
    return out


def _walk(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("block", "rescue", "always"):
            if key in node:
                yield from _walk(node[key])


def role_tasks():
    for role_dir in sorted(p for p in ROLES.iterdir()
                           if p.is_dir() and (p / "tasks").exists()):
        for task_file in sorted((role_dir / "tasks").glob("*.yml")):
            for task in _walk(yaml.safe_load(task_file.read_text()) or {}):
                if isinstance(task, dict):
                    yield role_dir, task_file, task


def command_text(task: dict):
    for key in ("script", "command", "shell",
                "ansible.builtin.script", "ansible.builtin.command", "ansible.builtin.shell"):
        if key in task:
            value = task[key]
            if isinstance(value, dict):
                return str(value.get("cmd") or value.get("_raw_params") or value)
            return str(value)
    return None


def test_no_role_references_the_manager_profile_cron_store():
    """The dead-path class: a hard-coded profiles/manager/cron/jobs.json is
    right on exactly one host (node-a) and silently audits nothing on every
    other. Roles must say ``{{ cron_hermes_home }}/cron/jobs.json``."""
    offenders = []
    for role_dir, task_file, task in role_tasks():
        for scanned in (command_text(task), str(task.get("vars", "")),
                        str(task.get("loop", ""))):
            if scanned and "profiles/manager/cron/jobs.json" in scanned.replace(" ", ""):
                offenders.append(f"{task_file.relative_to(REPO)}: {task.get('name', '?')}")
    assert offenders == [], (
        "role task(s) hard-code the manager-profile cron store "
        "(use {{ cron_hermes_home }}/cron/jobs.json):\n  " + "\n  ".join(offenders))


def test_role_jobs_arguments_render_to_the_owners_store():
    """Every ``--jobs`` argument that names a cron store must resolve to the
    store of the host's cron home under BOTH host models."""
    offenders = []
    for role_dir, task_file, task in role_tasks():
        text = command_text(task)
        if not text or "--jobs" not in text:
            continue
        for model_name, model in HOST_MODELS.items():
            # Capture up to the next flag or end-of-line so a Jinja arg with
            # internal spaces ({{ cron_hermes_home }}/cron/jobs.json) is
            # captured whole, then rendered, then checked.
            for m in re.finditer(r"--jobs\s+(.+?)(?=\s+--\w|\s*$)", text):
                arg = render(m.group(1).strip(), model)
                if arg.endswith("/cron/jobs.json"):
                    want = model["cron_hermes_home"] + "/cron/jobs.json"
                    if arg != want:
                        offenders.append(f"{task_file.relative_to(REPO)} "
                                         f"[{model_name}]: --jobs {arg} != {want}")
    assert offenders == [], "cron store --jobs drift:\n  " + "\n  ".join(offenders)


def test_static_governance_unit_is_gone():
    """The unit carries per-host paths now; a stale un-templated copy in
    systemd/ would be re-installed verbatim by anything that globs that dir."""
    assert not OLD_STATIC_UNIT.exists(), (
        f"{OLD_STATIC_UNIT.relative_to(REPO)} must not exist: the unit is "
        f"templated per host at {UNIT_TEMPLATE.relative_to(REPO)}")


def test_governance_unit_installs_under_the_host_home_dir():
    """The unit-install dests must use the per-host ``{{ home_dir }}`` — NOT
    ``lookup('env','HOME')``, which resolves on the CONTROLLER and ignores the
    home_dir overrides of node-c/node-d (/home/debian) and
    node-e/node-f/node-g (/home/fleet). A copy to a controller-home path either
    fails loudly (uncreatable dir, aborting the whole governance converge) or,
    worse, lands a unit no user manager ever reads — leaving the STALE unit
    (pointing at the dead manager store) in place: exactly the silent-failure
    class this card exists to kill. roles/29-live-router/defaults/main.yml
    documents the same rule for its user systemd dir."""
    offenders = []
    for role_dir, task_file, task in role_tasks():
        if role_dir.name != "46-cron-dispatcher":
            continue
        for scanned in (str(v) for v in task.values() if isinstance(v, (str, dict, list))):
            if "lookup('env','HOME')" in scanned or 'lookup("env","HOME")' in scanned:
                offenders.append(f"{task_file.relative_to(REPO)}: {task.get('name', '?')}")
                break
    assert offenders == [], (
        "role-46 dest uses controller-home lookup instead of {{ home_dir }}:\\n  "
        + "\\n  ".join(offenders))


@pytest.mark.parametrize("model_name", HOST_MODELS, ids=HOST_MODELS.keys())
def test_governance_unit_targets_the_owners_store(model_name):
    """The rendered cron-governance unit must run both guards against the store
    the host's scheduler actually ticks, from scripts installed in that home."""
    model = HOST_MODELS[model_name]
    rendered = render(UNIT_TEMPLATE.read_text(), model)
    home = model["cron_hermes_home"]
    execs = re.findall(r"ExecStart=(.+)", rendered)
    assert len(execs) >= 2, rendered
    for exe in execs:
        assert f"--jobs {home}/cron/jobs.json" in exe, exe
        assert exe.startswith(home + "/scripts/"), exe
        if "profiles/manager" in exe:
            # Legal only on the divergent host whose cron home IS the manager
            # profile (node-a). On a default-home host this string means the
            # unit is pointing at a store nothing ticks — the original bug.
            assert home.endswith("/profiles/manager"), exe
    # The guards' fallback resolution (~/.hermes when HERMES_HOME is unset)
    # would point a divergent host at the wrong store: pin the environment so
    # the unit and the guards cannot disagree.
    m = re.search(r'Environment="HERMES_HOME=(.+?)"', rendered)
    assert m and m.group(1) == home, rendered


_PAIR = re.compile(r"(\w+)\s*~\s*'([^']+)'")


def _loop_dirs(loop_arg: str, model: dict) -> list[str]:
    """Render the second operand of a ``product([dir, ...])`` loop: each entry
    is ``var ~ '/literal'`` (concatenation) or a bare ``'/literal'``. Entries
    whose variable is not in the host model are skipped — they install outside
    the cron home and can never satisfy the unit's wanted paths."""
    dirs = []
    for var, lit in _PAIR.findall(loop_arg):
        if var in model:
            dirs.append(model[var] + lit)
    stripped = _PAIR.sub("()", loop_arg)  # keep bare literals from double-counting
    dirs += re.findall(r"'([^']+)'", stripped)
    return dirs


def _render_lenient(text: str, model: dict) -> str | None:
    """Render a dest template; None when it names a variable outside the host
    model (out of scope for the unit-vs-role contract)."""
    out = re.sub(r"\{\{\s*([\w.]+)\s*\}\}",
                 lambda m: model.get(m.group(1).strip(), "<?>"), text)
    return None if "<?>" in out else out


def _installed_paths(task: dict, model: dict) -> set[str]:
    """Every dest path a role-46 copy task installs, rendered under the model."""
    out: set[str] = set()
    for module in ("copy", "ansible.builtin.copy"):
        spec = task.get(module)
        if not isinstance(spec, dict):
            continue
        dest = str(spec.get("dest", ""))
        if not dest:
            continue
        loop = task.get("loop")
        if isinstance(loop, str):
            # Jinja expression: ['s.py', ...] | product([var ~ '/d', ...]) | list
            head, sep, tail = loop.partition("|")
            if not sep:
                continue
            names = re.findall(r"'([^']+)'", head)
            prod = re.search(r"product\(\[(.*?)\]\)", tail, re.S)
            dirs = _loop_dirs(prod.group(1), model) if prod else []
            for name in names:
                for d in dirs:
                    out.add(f"{d}/{name}")
        elif isinstance(loop, list):
            if "{{ item }}" in dest:
                for item in loop:
                    r = _render_lenient(dest.replace("{{ item }}", str(item)), model)
                    if r:
                        out.add(r)
            else:
                r = _render_lenient(dest, model)
                if r:
                    out.add(r)
        else:
            r = _render_lenient(dest, model)
            if r:
                out.add(r)
    return out


@pytest.mark.parametrize("model_name", HOST_MODELS, ids=HOST_MODELS.keys())
def test_unit_scripts_are_installed_by_the_role(model_name):
    """Every script the rendered unit executes must be installed by role 46
    into that same home's scripts dir (the install/move class of t_d2138f4f,
    applied to the unit itself)."""
    model = HOST_MODELS[model_name]
    rendered = render(UNIT_TEMPLATE.read_text(), model)
    wanted = {m.group(1) for exe in re.findall(r"ExecStart=(.+)", rendered)
              if (m := re.match(r"(\S+\.py)", exe))}
    installed: set[str] = set()
    for _role, task_file, task in role_tasks():
        if task_file.parent.parent.name != "46-cron-dispatcher":
            continue
        installed |= _installed_paths(task, model)
    missing = {w for w in wanted if w not in installed}
    assert missing == set(), (
        f"cron-governance unit executes {missing} but role 46 never installs "
        f"them into {model['cron_hermes_home']}/scripts")


def test_guard_scripts_have_no_manager_profile_store_default():
    """The script-side defaults must derive from the owning home
    ($HERMES_HOME else ~/.hermes), never from a hard-coded manager profile."""
    for name in ("cron_agent_guard.py", "cron_expiry.py"):
        src = (REPO / "scripts" / "fleet" / name).read_text()
        bad = [line.strip() for line in src.splitlines()
               if '"profiles"' in line and '"manager"' in line and "cron" in line]
        assert bad == [], f"{name} still defaults against the manager profile store: {bad}"


def test_state_sync_snapshots_the_default_home_store():
    """state_sync must snapshot the store that actually runs on default-home
    hosts (~/.hermes/cron/jobs.json), not only the manager-profile store that
    is live on node-a (card t_e2f5577b sweep)."""
    src = (REPO / "scripts" / "sync" / "state_sync.py").read_text()
    assert '"~/.hermes/cron/jobs.json"' in src, (
        "scripts/sync/state_sync.py lost the default-home cron store mapping")
    # and it must remain a sanitized snapshot, like the manager store
    m = re.search(r'\{"name": "[\w-]+", "kind": "sanitize-json",\s*'
                  r'"src": "~/.hermes/cron/jobs.json"', src)
    assert m, "default-home cron store must be synced as sanitize-json"
