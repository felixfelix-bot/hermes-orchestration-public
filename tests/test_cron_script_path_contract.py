#!/usr/bin/env python3
"""Cron script path contract — card t_d2138f4f (the ``Script not found`` class).

The cron scheduler resolves a job's relative ``script:`` under the scripts dir of
the Hermes home that OWNS the job::

    <home>/scripts/<name>      home = $HERMES_HOME or ~/.hermes
                               (cron/scheduler.py -> _get_hermes_home()/scripts)

A role that registers a job with ``--hermes-home {{ cron_hermes_home }}`` must
therefore install that script into ``{{ cron_hermes_home }}/scripts/``.

What broke (2026-09-25): three ENABLED jobs in the *default* home's store
(unified-system-alert, home-integrity, proxy-watchdog) had their scripts installed
only into ``~/.hermes/profiles/manager/scripts/``. Every tick failed with
``Script not found: ...`` and, because those jobs are deliver=local, nothing was
ever delivered. The installs were not accidental: an earlier card (t_a8401ded)
watched failures on a host whose cron home *is* the manager profile and
generalised "the scheduler resolves under the PROFILE scripts dir" from it. The
real rule is "the scripts dir of the home that owns the job" — which is the same
thing on that host and a different thing everywhere else.

Host models for the static check: the contract is rendered against a
default-home host (inventory ``all:vars`` on node-b/fleet) AND a host whose
``cron_hermes_home`` is the manager PROFILE home (node-a-style override), so
``{{ hermes_home }}`` and ``{{ cron_hermes_home }}`` cannot be confused. Roles
must reference the variable rather than hard-code a profile path so the same
sources stay correct on a host where those differ.

Hermetic (parses role sources); the optional live-store check skips when there is
no cron store, e.g. in CI.
"""
from __future__ import annotations

import importlib.util
import os
import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parent.parent
ROLES = REPO / "roles"

# Inventory host models the contract is checked against. ``node-b``-style hosts
# carry the ``all:vars`` group defaults (both homes = ~/.hermes); ``node-a``
# overrides ``cron_hermes_home`` to the manager PROFILE home, so there
# ``{{ hermes_home }}`` != ``{{ cron_hermes_home }}`` and a role that installs
# into the wrong one of the two recreates this card's bug for its jobs.
HOST_MODELS = {
    "default-home host (node-b)": {
        "hermes_home": "~/.hermes",
        "cron_hermes_home": "~/.hermes",
        "scripts_dir": "~/.hermes/scripts",
        "repo_dir": "~/hermes-orchestration",
    },
    "divergent-home host (node-a)": {
        "hermes_home": "~/.hermes",
        "cron_hermes_home": "~/.hermes/profiles/manager",
        "scripts_dir": "~/.hermes/scripts",
        "repo_dir": "~/hermes-orchestration",
    },
}
HOST_VARS = HOST_MODELS["default-home host (node-b)"]

CMD_KEYS = ("script", "command", "shell",
            "ansible.builtin.script", "ansible.builtin.command", "ansible.builtin.shell")
COPY_KEYS = ("copy", "ansible.builtin.copy")


def render(expr: str, model: dict | None = None) -> str:
    """Resolve the handful of inventory vars the contract is written in."""
    model = model or HOST_VARS
    return re.sub(r"\{\{\s*([\w.]+)\s*\}\}",
                  lambda m: model.get(m.group(1).strip(), "<?>"),
                  expr).replace(" ", "")


def _walk(node):
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("block", "rescue", "always"):
            if key in node:
                yield from _walk(node[key])


def _tasks(role_dir: Path):
    for task_file in sorted((role_dir / "tasks").glob("*.yml")):
        for task in _walk(yaml.safe_load(task_file.read_text())):
            if isinstance(task, dict):
                yield task_file, task


def _command_text(task: dict):
    for key in task:
        if key in CMD_KEYS:
            value = task[key]
            if isinstance(value, dict):
                return str(value.get("cmd") or value.get("_raw_params") or value)
            return str(value)
    return None


def registrations(role_dir: Path) -> list[dict]:
    """Every cron registration in the role: job name, script name, target home."""
    out = []
    for _file, task in _tasks(role_dir):
        text = _command_text(task)
        if not text or ("ensure_cron.py" not in text and not re.search(r"cron\s+create", text)):
            continue
        script = re.search(r"--script\s+([^\s\\'\"]+)", text)
        if not script:
            continue
        name = re.search(r"--name\s+([^\s\\'\"]+)", text)
        home = re.search(r"--hermes-home\s+(.+?)(?=\s+--|\s*$)", text)
        out.append({
            "job": name.group(1) if name else "?",
            "script": script.group(1),
            "home": home.group(1).strip() if home else "{{ hermes_home }}",
            "how": "ensure_cron" if "ensure_cron.py" in text else "cron create",
        })
    return out


def installs(role_dir: Path) -> list[tuple[str, str]]:
    """Every ``<home>/scripts/<name>`` a copy task installs: (home, name)."""
    out = []
    for _file, task in _tasks(role_dir):
        module = next((k for k in task if k in COPY_KEYS), None)
        if not module or not isinstance(task[module], dict):
            continue
        dest = task[module].get("dest")
        if not isinstance(dest, str):
            continue
        loop = task.get("loop") or []
        if "{{item}}" in dest.replace(" ", ""):
            prefix, _, suffix = dest.partition("{{ item }}")
            dests = [f"{prefix}{item}{suffix}" for item in (loop if isinstance(loop, list) else [])]
        else:
            dests = [dest]
        for candidate in dests:
            match = re.match(r"^(?P<home>.+?)/scripts/(?P<name>[^/]+)$", candidate.strip())
            if match:
                out.append((match.group("home"), match.group("name")))
    return out


def role_dirs() -> list[Path]:
    return sorted(p for p in ROLES.iterdir() if p.is_dir() and (p / "tasks").exists())


def violations(model: dict | None = None, roles: tuple[str, ...] | None = None) -> list[str]:
    """Roles that install their own registered cron script somewhere other than
    the scripts dir of the home the job is registered in."""
    found = []
    dirs = (role_dirs() if roles is None
            else [ROLES / r for r in roles if (ROLES / r / "tasks").exists()])
    for role_dir in sorted(dirs):
        role_installs = installs(role_dir)
        for reg in registrations(role_dir):
            if "{{" in reg["script"]:
                continue  # templated script name: not statically checkable
            under_scripts = [home for home, name in role_installs if name == reg["script"]]
            if not under_scripts:
                continue  # installed by another role/mechanism — not this contract
            want = render(reg["home"], model)
            if not any(render(home, model) == want for home in under_scripts):
                found.append(
                    f"{role_dir.name}: job {reg['job']!r} ({reg['how']}) runs "
                    f"{reg['script']!r} from home {reg['home']} ({want}/scripts) but the "
                    f"role only installs it under {under_scripts}")
    return found


# The roles this card (t_d2138f4f) touched; they must hold the contract under
# BOTH host models. Roles outside this set are checked against the default-home
# model only — their divergent-home state is pinned below.
# 43-provider-probe joined at the 2026-10-08 re-open: its sell-ledger job was
# the pinned debt that went LIVE (50 silent hourly failures on node-a).
IN_SCOPE_ROLES = ("11-alert-integrity", "24-disk-reaper", "29-live-router",
                  "43-provider-probe")

# Latent defects of the same class, measured 2026-09-25 on the divergent model:
# these roles register jobs with `--hermes-home {{ cron_hermes_home }}` but
# install the script only under `{{ hermes_home }}/scripts` — i.e. on a host
# where the two homes differ (node-a) those jobs cannot resolve their script.
# Pre-existing (not introduced by this card) and deliberately NOT fixed here to
# keep the change scoped; this pin makes the debt visible and fails loudly when
# one of them is fixed (move the role into IN_SCOPE_ROLES and shrink this set)
# or when a new one appears.
KNOWN_DIVERGENT_HOME_VIOLATIONS = {
    "15-quality-gates: job 'completion-watch' (ensure_cron) runs 'completion_watch.py'",
    "17-secret-sweep: job 'secret-sweep' (ensure_cron) runs 'secret_sweep.sh'",
    # "23-state-sync: job 'state-sync' (ensure_cron) runs 'state-sync.sh'" was
    # here until 2026-10-11: role 23 registered a state-sync cron job whose
    # wrapper it installed into {{ hermes_home }}/scripts, so on node-a (cron
    # home = the manager profile) the job could never resolve its script. It had
    # never run once. Fixed by retiring the registration outright — systemd
    # (hermes-state-sync.timer + hermes-state-merge.timer) is the single runner,
    # and ensure_cron --create-if-missing made a bare `cron delete` futile (the
    # next converge recreated it and the breaker paged again). See
    # tests/test_state_sync_single_runner.py.
    "23-state-sync: job 'lkg-snapshot' (ensure_cron) runs 'lkg-snapshot.sh'",
}


def _key(v: str) -> str:
    return v.split(" from home")[0]


def test_all_roles_hold_the_contract_on_a_default_home_host():
    found = violations(HOST_MODELS["default-home host (node-b)"])
    assert found == [], "cron script path contract violated:\n  " + "\n  ".join(found)


@pytest.mark.parametrize("model", HOST_MODELS.values(), ids=HOST_MODELS.keys())
def test_in_scope_roles_hold_the_contract_on_both_host_models(model):
    found = violations(model, IN_SCOPE_ROLES)
    assert found == [], "cron script path contract violated:\n  " + "\n  ".join(found)


def test_latent_divergent_home_violations_are_pinned():
    """Out-of-scope roles must match the pinned debt exactly: no new violations
    of the class, and a fix to a pinned role must update this pin."""
    out_of_scope = tuple(r for r in
                         (p.name for p in role_dirs())
                         if r not in IN_SCOPE_ROLES)
    found = { _key(v) for v in violations(HOST_MODELS["divergent-home host (node-a)"],
                                          out_of_scope) }
    assert found == KNOWN_DIVERGENT_HOME_VIOLATIONS, (
        f"divergent-home violations changed: new={sorted(found - KNOWN_DIVERGENT_HOME_VIOLATIONS)} "
        f"fixed={sorted(KNOWN_DIVERGENT_HOME_VIOLATIONS - found)} — if a role was fixed, "
        f"move it into IN_SCOPE_ROLES and shrink the pin; if one is new, fix it or pin it "
        f"with a comment")


@pytest.mark.parametrize("model", HOST_MODELS.values(), ids=HOST_MODELS.keys())
def test_the_three_dead_jobs_are_installed_into_the_cron_home(model):
    """The named acceptance set from the card, stated explicitly."""
    expected = {
        "11-alert-integrity": ["fleet_home_guard.py", "unified-system-alert.sh"],
        "29-live-router": ["proxy-watchdog.sh"],
        "43-provider-probe": ["sell_ledger.py"],  # 2026-10-08 re-open: the live one
    }
    for role, scripts in expected.items():
        role_installs = installs(ROLES / role)
        regs = {r["script"]: r for r in registrations(ROLES / role)}
        for script in scripts:
            assert script in regs, f"{script} is no longer registered by role {role}"
            want = render(regs[script]["home"], model)
            got = [render(home, model) for home, name in role_installs if name == script]
            assert want in got, (
                f"role {role} runs {script!r} from {want}/scripts but installs it under {got}")


# Card t_c33719b8 — round-2 findings 10/11 of the t_d2138f4f review: the
# silent-skip class also lived on COPY tasks. ``failed_when: false`` on a copy
# swallows a failed install (missing src, unwritable dest, missing parent) and
# the converge still reports success — exactly how the last silent script
# losses happened. A copy task has no rc/stderr to inspect, so fail-loud
# simply means "no ``failed_when`` override at all" (module default failure),
# the same treatment the round-2 proxy-watchdog copy got (707e395). And every
# dest dir must be guaranteed by the role itself (``file: state=directory``):
# on the divergent model role 29's old second target ``{{ hermes_home }}/
# scripts`` was created by no-one, so removing the swallow alone would have
# turned a silent skip into a hard failure on a fresh host.
IN_SCOPE_SCRIPT_COPIES = {
    "11-alert-integrity": {"cron_script_guard.py"},
    "24-disk-reaper": {"telemetry-retention.sh", "worktree-quarantine.sh"},
    "29-live-router": {"run-converge.sh"},
    "43-provider-probe": {"sell_ledger.py"},
}
FILE_KEYS = ("file", "ansible.builtin.file")


def _copy_dests(task: dict) -> list[str]:
    """Absolute dests of a copy task, loop-aware (same rules as installs())."""
    module = next((k for k in task if k in COPY_KEYS), None)
    if not module or not isinstance(task[module], dict):
        return []
    dest = task[module].get("dest")
    if not isinstance(dest, str):
        return []
    loop = task.get("loop") or []
    if "{{item}}" in dest.replace(" ", ""):
        prefix, _, suffix = dest.partition("{{ item }}")
        return [f"{prefix}{item}{suffix}" for item in (loop if isinstance(loop, list) else [])]
    return [dest]


def in_scope_copy_tasks() -> dict[tuple[str, str], dict]:
    """(role, script basename) -> the copy task that installs it."""
    found: dict[tuple[str, str], dict] = {}
    for role, scripts in IN_SCOPE_SCRIPT_COPIES.items():
        for _file, task in _tasks(ROLES / role):
            if not any(k in task for k in COPY_KEYS):
                continue
            for dest in _copy_dests(task):
                name = dest.rstrip("/").split("/")[-1]
                if name in scripts:
                    found.setdefault((role, name), task)
    return found


def guaranteed_dirs(role_dir: Path, model: dict) -> set[str]:
    """Dirs the role itself creates (``file: state=directory``), rendered."""
    out: set[str] = set()
    for _file, task in _tasks(role_dir):
        module = next((k for k in task if k in FILE_KEYS), None)
        if not module or not isinstance(task[module], dict):
            continue
        if str(task[module].get("state", "")).lower() != "directory":
            continue
        path = task[module].get("path")
        if not isinstance(path, str):
            continue
        loop = task.get("loop") or []
        if "{{ item }}" in path:
            prefix, _, suffix = path.partition("{{ item }}")
            for item in (loop if isinstance(loop, list) else []):
                out.add(render(f"{prefix}{item}{suffix}", model))
        else:
            out.add(render(path, model))
    return out


@pytest.mark.parametrize("model", HOST_MODELS.values(), ids=HOST_MODELS.keys())
def test_in_scope_script_copies_fail_loud(model):
    """t_c33719b8 finding 10: no ``failed_when`` swallow on the script copies."""
    tasks = in_scope_copy_tasks()
    for (role, script), task in sorted(tasks.items()):
        assert "failed_when" not in task, (
            f"{role}: copy of {script!r} still swallows failures "
            f"(failed_when: {task.get('failed_when')!r}) — a fresh converge "
            f"can silently skip the install (t_c33719b8, finding 10)")
    # the pin must not rot: every in-scope script still has its copy task
    expected = {(r, s) for r, ss in IN_SCOPE_SCRIPT_COPIES.items() for s in ss}
    assert expected == set(tasks), (
        f"in-scope script copies changed: new={sorted(set(tasks) - expected)} "
        f"gone={sorted(expected - set(tasks))} — update IN_SCOPE_SCRIPT_COPIES")


@pytest.mark.parametrize("model", HOST_MODELS.values(), ids=HOST_MODELS.keys())
def test_in_scope_script_copy_dests_are_role_guaranteed_dirs(model):
    """t_c33719b8 finding 11: every dest dir is created by the role itself,
    under THIS host model (role 29's old ``{{ hermes_home }}/scripts`` second
    target was guaranteed by no-one on the divergent model)."""
    for (role, script), task in sorted(in_scope_copy_tasks().items()):
        ok = guaranteed_dirs(ROLES / role, model)
        for dest in _copy_dests(task):
            want = render(dest.rsplit("/", 1)[0], model)
            assert want in ok, (
                f"{role}: {script!r} is copied into {want}, which the role "
                f"never creates (file: state=directory) — either guarantee "
                f"the dir or install only into dirs the role guarantees")


@pytest.mark.parametrize("model", HOST_MODELS.values(), ids=HOST_MODELS.keys())
def test_t_c33719b8_script_set_installed_into_the_registration_home(model):
    """The named acceptance set from card t_c33719b8, stated explicitly."""
    expected = {
        "11-alert-integrity": ["cron_script_guard.py"],
        "24-disk-reaper": ["telemetry-retention.sh", "worktree-quarantine.sh"],
        "29-live-router": ["run-converge.sh"],
        "43-provider-probe": ["sell_ledger.py"],  # 2026-10-08 re-open
    }
    for role, scripts in expected.items():
        role_installs = installs(ROLES / role)
        regs = {r["script"]: r for r in registrations(ROLES / role)}
        for script in scripts:
            assert script in regs, f"{script} is no longer registered by role {role}"
            want = render(regs[script]["home"], model)
            got = [render(home, model) for home, name in role_installs if name == script]
            assert want in got, (
                f"role {role} runs {script!r} from {want}/scripts but installs it under {got}")


def test_live_store_has_no_enabled_job_with_an_unresolvable_script():
    """End-to-end: what the schedulers on this host would actually do.

    Audits every store that exists — ``$HERMES_HOME`` (a profile session) and the
    default ``~/.hermes`` home (the gateway unit sets HERMES_HOME=~/.hermes, so on
    a worker profile the two differ). Skips where there is no cron store at all
    (CI, fresh nodes).
    """
    homes = []
    for candidate in (os.environ.get("HERMES_HOME"), "~/.hermes"):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path not in homes:
            homes.append(path)
    stores = [h for h in homes if (h / "cron" / "jobs.json").exists()]
    if not stores:
        pytest.skip("no local cron store to audit")

    spec = importlib.util.spec_from_file_location(
        "cron_script_guard_live", REPO / "scripts" / "fleet" / "cron_script_guard.py")
    assert spec and spec.loader
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    broken = {}
    for home in stores:
        items = guard.findings(guard.load_jobs(home / "cron" / "jobs.json"),
                               home / "scripts", home / "cron" / "output")
        if items:
            broken[str(home)] = guard.render(items)
    assert broken == {}, "enabled jobs that cannot run:\n" + "\n".join(
        f"--- {home}\n{text}" for home, text in broken.items())
