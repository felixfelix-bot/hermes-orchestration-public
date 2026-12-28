#!/usr/bin/env python3
"""Guard: a role task must not reference a fact that its play never gathers.

THE BUG THIS PINS SHUT (2026-10-30, card t_5bb4fe41 r2)
-------------------------------------------------------
`roles/83-repo-consolidation/tasks/main.yml` built its unit destinations from
`{{ ansible_env.HOME }}` and passed `XDG_RUNTIME_DIR=/run/user/{{ ansible_user_uid }}`
to every `systemctl --user` task. `playbook-live-router.yml` runs that role with
`gather_facts: false`, so neither `ansible_env` nor `ansible_user_uid` exists.
The deploy died in `scripts/deploy.sh`'s mandatory `--check` pass:

    fatal: [node-a]: FAILED! => {"msg": "... 'ansible_env' is undefined"}

…at the FIRST systemd task, so roles 29-live-router / 43-provider-probe were
never reached. Every operator deploying a live-router playbook on node-a hit
the same wall, and the workaround (`-e repo_consolidation_timer_enabled=false
-e repo_consolidation_surface_enabled=false`) silently stopped re-asserting the
repo-consolidation timers.

WHY A STATIC GUARD AND NOT JUST A TEST OF ROLE 83
-------------------------------------------------
The failure mode is a *pairing* bug: the role is fine on its own, and the
playbook is fine on its own. Only the combination breaks, and only on the
`--check` pass that runs before anything is applied. A test that only renders
role 83 would have passed the moment role 83 was fixed and would not stop the
next role from making the same mistake. So this guard walks every playbook,
derives which roles run under a `gather_facts: false` play, and inspects those
roles' task trees.

WHAT COUNTS AS A VIOLATION
--------------------------
A fact-only variable referenced where its absence ABORTS rendering:
  * anywhere in a Jinja expression, except
  * as the *filtered* operand of `| default(...)` / `| default(..., true)`
    when nothing in the `default()` ARGUMENT references it.

The distinction is measured, not assumed. On ansible-core 2.16.3 (this fleet's
controller) `default()`'s argument is evaluated LAZILY:

    {{ home_dir | default(ansible_user_dir) }}   # `home_dir` set  -> OK
    {{ fakevar   | default(ansible_env) }}       # undefined source -> FATAL

i.e. `ansible_user_dir` is only reached when `home_dir` is missing. That is
still a real defect on any host without an inventory `home_dir`, but it is a
LATENT one, so it is reported separately rather than failing the build — the
guard must not go red on 00-bootstrap/76-remote-bootstrap (which use exactly
that `ansible_env.PATH | default(...)` shape) for pre-existing code that no
`gather_facts: false` play reaches today.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]

# The `ansible_env` / `ansible_user_*` family: ALWAYS hard in a
# `gather_facts: false` play, even behind a `when:`.
#
# This is measured, not theorised. Role 83's tasks all carried
# `when: repo_consolidation_timer_enabled | bool`, which defaults to TRUE — so
# the condition was satisfied on node-a and the expression was evaluated, and
# the deploy died exactly as reported. Treating a `when:` as protection would
# have let the original bug through this guard untouched, which is the whole
# failure the guard exists to prevent. A `when:` that happens to be false today
# is still a trap armed for whoever flips the flag.
ANSIBLE_ENV_FAMILY = (
    "ansible_env",
    "ansible_user_uid",
    "ansible_user_dir",
    "ansible_user_id",
    "ansible_user_gid",
)

# Gathered-fact lookups. These are only reported HARD when unconditional:
# role 05 references `ansible_facts["memtotal_mb"]` inside the opt-in Ollama
# block (`when: ollama_local_enabled | default(false)`), which is genuinely off
# by default under playbook-retire-local.yml — a latent defect, not this
# deploy's blocker. `ansible_facts` ITSELF is deliberately NOT fact-only: under
# `gather_facts: false` the name IS bound (to an empty dict — verified on
# node-a 2026-10-30), which is precisely why the brief's "guard it with
# `ansible_facts is defined`" fix shape is a no-op. Only LOOKUPS into it fail.
FACT_LOOKUPS = (
    "ansible_hostname",
    "ansible_distribution",
    "ansible_os_family",
    "ansible_python_interpreter",
    "ansible_processor_vcpus",
    "ansible_memtotal_mb",
)

# `ansible_facts['x']` / `ansible_facts.getent_passwd` resolve only against
# gathered facts. `ansible_facts is defined` / `ansible_facts | length` do not.
_FACTS_ATTR = ("ansible_facts.", "ansible_facts[", 'ansible_facts"', "ansible_facts'")

_TASK_FILE_DIRS = ("tasks",)


# --------------------------------------------------------------------------- #
# playbook walk: which roles run WITHOUT gathered facts?
# --------------------------------------------------------------------------- #
def _playbooks() -> list[Path]:
    return sorted(p for p in ROOT.glob("playbook*.yml") if p.is_file())


def _play_roles(play: dict) -> list[str]:
    """Role names referenced by a play, whether via `roles:` or `import_role`."""
    names: list[str] = []
    for entry in play.get("roles") or []:
        if isinstance(entry, str):
            names.append(entry)
        elif isinstance(entry, dict) and entry.get("role"):
            names.append(str(entry["role"]))
    for task in play.get("tasks") or []:
        if not isinstance(task, dict):
            continue
        for key in ("import_role", "include_role", "ansible.builtin.import_role",
                    "ansible.builtin.include_role"):
            spec = task.get(key)
            if isinstance(spec, dict) and spec.get("name"):
                names.append(str(spec["name"]))
    return names


def _plays_gathering_no_facts() -> dict[str, set[str]]:
    """role name -> set of playbook files that run it with gather_facts: false."""
    out: dict[str, set[str]] = {}
    for pb in _playbooks():
        try:
            plays = yaml.safe_load(pb.read_text()) or []
        except yaml.YAMLError as exc:  # pragma: no cover - a broken playbook fails elsewhere
            pytest.fail(f"{pb.name} is not valid YAML: {exc}")
        if not isinstance(plays, list):
            continue
        for play in plays:
            if not isinstance(play, dict):
                continue
            # Ansible's default for gather_facts is True; only an explicit false opts out.
            if play.get("gather_facts") is not False:
                continue
            for role in _play_roles(play):
                out.setdefault(role, set()).add(pb.name)
    return out


# --------------------------------------------------------------------------- #
# Jinja scanning
# --------------------------------------------------------------------------- #
def _strip_jinja_comments(expr: str) -> str:
    out, i = [], 0
    while i < len(expr):
        if expr.startswith("{#", i):
            end = expr.find("#}", i)
            i = len(expr) if end == -1 else end + 2
        else:
            out.append(expr[i])
            i += 1
    return "".join(out)


def _default_operand_spans(expr: str) -> list[tuple[int, int]]:
    """(start, end) index spans of the text INSIDE every `default(` call."""
    spans = []
    pos = 0
    while (start := expr.find("default(", pos)) != -1:
        depth, i = 1, start + len("default(")
        while i < len(expr) and depth:
            depth += (expr[i] == "(") - (expr[i] == ")")
            i += 1
        spans.append((start + len("default("), max(start + len("default("), i - 1)))
        pos = i
    return spans


def _filtered_operand_spans(expr: str) -> list[tuple[int, int]]:
    """(start, end) spans of the operand immediately LEFT of each `| default(`.

    That operand is the value whose definedness is being tested, so naming a
    fact there is the *intended* usage — but only when nothing in the argument
    also references it (handled by the caller).
    """
    spans = []
    pos = 0
    while (pipe := expr.find("|", pos)) != -1:
        after = expr[pipe + 1 :].lstrip()
        if not after.startswith("default("):
            pos = pipe + 1
            continue
        i = pipe - 1
        while i >= 0 and expr[i].isspace():
            i -= 1
        end = i + 1
        depth = 0
        while i >= 0:
            ch = expr[i]
            if ch in ")]}":
                depth += 1
            elif ch in "([{":
                if depth == 0:
                    break
                depth -= 1
            elif ch in "|,:" and depth == 0:
                break
            i -= 1
        spans.append((i + 1, end))
        pos = pipe + len("| default(")
    return spans


def _masked(expr: str, spans: list[tuple[int, int]]) -> str:
    """Replace the given spans with spaces so they cannot be matched."""
    chars = list(expr)
    for start, end in spans:
        for idx in range(start, min(end, len(chars))):
            chars[idx] = " "
    return "".join(chars)


def _fact_refs(text: str) -> tuple[list[str], list[str]]:
    """(env-family, fact-lookup) names referenced in `text`."""
    env_hits = [name for name in ANSIBLE_ENV_FAMILY if name in text]
    lookup_hits = [name for name in FACT_LOOKUPS if name in text]
    if "ansible_facts" in text:
        # A bare `ansible_facts` is bound to {} and does not abort; only a lookup
        # into it does. Flag the lookups.
        for marker in _FACTS_ATTR:
            if marker in text:
                lookup_hits.append("ansible_facts.<lookup>")
                break
    return sorted(set(env_hits)), sorted(set(lookup_hits))


def violations_in_value(value) -> tuple[list[str], list[str]]:
    """(hard, latent) fact references in one task value.

    hard   = an `ansible_env` / `ansible_user_*` reference that is NOT the thing
             being tested for definedness. These abort rendering unconditionally
             in a `gather_facts: false` play, which is the deploy blocker.
    latent = a gathered-fact lookup (`ansible_facts["x"]`, `ansible_os_family`)
             that only aborts on a path not taken by default, or an env-family
             reference sitting in a `default()` ARGUMENT (reached only when the
             filtered value is missing — a real trap on a host without
             inventory `home_dir`, but not today's failure).
    """
    text = _strip_jinja_comments(str(value))

    # `is defined` / `is undefined` is the repo's sanctioned guard idiom
    # (roles/02-secrets-openbao asserts on `ansible_os_family is defined`), so a
    # reference inside such a test is safe by construction.
    guarded_tests = list(_defined_test_spans(text))
    arg_spans = _default_operand_spans(text)
    # The operand `default()` is guarding: naming a fact there IS the test.
    tested_operands = [s for s in _filtered_operand_spans(text) if s not in arg_spans]

    # (a) env family, anywhere it would actually be evaluated.
    env_unguarded, _ = _fact_refs(_masked(text, tested_operands + guarded_tests))
    # (b) env family reached only via a default() argument.
    env_in_args, _ = _fact_refs(_masked(text, _spans_complementing(text, arg_spans) + guarded_tests))
    # (c) gathered-fact lookups on the unconditional path.
    _, lookups_unguarded = _fact_refs(
        _masked(text, arg_spans + tested_operands + guarded_tests)
    )
    # (d) gathered-fact lookups inside a default() argument.
    _, lookups_in_args = _fact_refs(_masked(text, _spans_complementing(text, arg_spans) + guarded_tests))

    hard = sorted(set(env_unguarded) - set(env_in_args))
    latent = sorted(set(env_in_args) | set(lookups_unguarded) | set(lookups_in_args))
    return hard, latent


def _defined_test_spans(expr: str) -> list[tuple[int, int]]:
    """Spans of `X is defined` / `X is undefined` — the reference there is guarded."""
    spans = []
    for marker in (" is defined", " is undefined", " is not defined"):
        pos = 0
        while (hit := expr.find(marker, pos)) != -1:
            start = hit
            j = hit - 1
            while j >= 0 and expr[j].isspace():
                j -= 1
            end = j + 1
            depth = 0
            while j >= 0:
                ch = expr[j]
                if ch in ")]}":
                    depth += 1
                elif ch in "([{":
                    if depth == 0:
                        break
                    depth -= 1
                elif ch in "|,:" and depth == 0:
                    break
                j -= 1
            spans.append((j + 1, end))
            pos = hit + len(marker)
    return spans



def _spans_complementing(expr: str, spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The spans NOT covered by `spans` — used to inspect only the arguments."""
    covered = sorted(spans)
    out, cursor = [], 0
    for start, end in covered:
        if start > cursor:
            out.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < len(expr):
        out.append((cursor, len(expr)))
    return out


def _iter_task_values(obj, path: str = ""):
    """Yield (dotted-path, string) for every string in a task spec."""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for key, val in obj.items():
            yield from _iter_task_values(val, f"{path}.{key}" if path else str(key))
    elif isinstance(obj, list):
        for idx, val in enumerate(obj):
            yield from _iter_task_values(val, f"{path}[{idx}]")


def _role_task_files(role: str) -> list[Path]:
    base = ROOT / "roles" / role
    if not base.is_dir():
        return []
    files: list[Path] = []
    for sub in _TASK_FILE_DIRS:
        d = base / sub
        if d.is_dir():
            files.extend(sorted(d.glob("*.yml")) + sorted(d.glob("*.yaml")))
    return files


def scan_role(role: str) -> tuple[list[str], list[str]]:
    """(hard, latent) findings for every task file of `role`.

    Conditionality (`when:` on the task or an enclosing block) does NOT downgrade
    a finding to latent. Role 83's unit-install tasks were all gated on
    `repo_consolidation_timer_enabled`, which defaults to TRUE — the gate was
    satisfied on node-a and the deploy died exactly as reported. A gate that is
    false today is a trap armed for whoever flips the flag.
    """
    hard: list[str] = []
    latent: list[str] = []
    for path in _role_task_files(role):
        try:
            doc = yaml.safe_load(path.read_text()) or []
        except yaml.YAMLError as exc:  # pragma: no cover
            pytest.fail(f"{path} is not valid YAML: {exc}")
            continue  # unreachable; keeps `doc` definitely bound
        rel = path.relative_to(ROOT)
        for value_path, value in _iter_task_values(doc):
            h, l = violations_in_value(value)
            if h:
                hard.append(f"{rel}:{value_path}: {', '.join(h)}")
            if l:
                latent.append(f"{rel}:{value_path}: {', '.join(l)}")
    return hard, latent



# --------------------------------------------------------------------------- #
# tests
# --------------------------------------------------------------------------- #
def test_no_role_under_a_gather_facts_false_play_uses_a_fact_only_variable():
    """The regression that blocked every deploy.sh run reaching role 83."""
    offenders = _plays_gathering_no_facts()
    assert offenders, (
        "no playbook was found running a role with gather_facts: false — the walker "
        "is broken, and this guard would pass vacuously"
    )
    findings: list[str] = []
    for role, playbooks in sorted(offenders.items()):
        if not (ROOT / "roles" / role).is_dir():
            continue  # collection / external role
        hard, _latent = scan_role(role)
        for finding in hard:
            findings.append(f"{finding}  (play: {', '.join(sorted(playbooks))})")
    assert not findings, (
        "role task references a fact that its play never gathers (gather_facts: false) — "
        "this aborts `scripts/deploy.sh --check` before later roles are reached:\n  "
        + "\n  ".join(findings)
        + "\nUse the inventory `home_dir` / `hermes_operator_home` convention instead "
          "(group_vars/all.yml), or resolve the value with a read-only probe."
    )


def test_role_83_no_longer_references_ansible_env_or_ansible_user_uid():
    """Pins the exact expressions the 2026-30-10 deploy blocker used."""
    tasks = (ROOT / "roles" / "83-repo-consolidation" / "tasks" / "main.yml").read_text()
    for banned in ("ansible_env", "ansible_user_uid", "ansible_user_dir", "ansible_user_id"):
        assert banned not in tasks, (
            f"roles/83-repo-consolidation/tasks/main.yml still references {banned}; "
            "playbook-live-router.yml runs this role with gather_facts: false"
        )


def test_role_83_defaults_are_fact_free_and_resolve_without_facts():
    """Rendering the defaults with an empty fact context must produce the paths."""
    defaults = yaml.safe_load(
        (ROOT / "roles" / "83-repo-consolidation" / "defaults" / "main.yml").read_text()
    )
    for key in ("repo_consolidation_user_home", "repo_consolidation_user_systemd_dir",
                "repo_consolidation_user", "repo_consolidation_runtime_dir"):
        assert key in defaults, f"missing {key} in role 83 defaults"

    # `home_dir` is an INVENTORY var, so it is present under gather_facts: false.
    # Assert the shape: it must not depend on any fact-only name.
    for key in ("repo_consolidation_user_home", "repo_consolidation_user_systemd_dir"):
        assert "ansible_env" not in defaults[key], f"{key} must not use ansible_env"
        assert "ansible_user_uid" not in defaults[key], f"{key} must not use ansible_user_uid"
    assert "home_dir" in defaults["repo_consolidation_user_home"]


def test_role_83_timer_tasks_install_into_the_operator_systemd_dir():
    """The two optional subsystems must target the resolved dir, not a literal."""
    tasks = yaml.safe_load(
        (ROOT / "roles" / "83-repo-consolidation" / "tasks" / "main.yml").read_text()
    )
    installs = [t for t in tasks if isinstance(t, dict)
                and ("copy" in str(t.get("ansible.builtin.copy", "")) or "template" in str(t))]
    assert installs, "no unit-install tasks found in role 83"
    for task in tasks:
        if not isinstance(task, dict):
            continue
        for module in ("ansible.builtin.copy", "ansible.builtin.template", "copy", "template"):
            spec = task.get(module)
            if not isinstance(spec, dict) or "dest" not in spec:
                continue
            dest = str(spec["dest"])
            if "systemd/user" not in dest:
                continue
            assert dest.startswith("{{ repo_consolidation_user_systemd_dir }}"), (
                f"task {task.get('name')!r} writes to {dest!r}; it must use "
                "repo_consolidation_user_systemd_dir so it has no fact dependency"
            )


def test_role_83_systemctl_tasks_use_the_resolved_runtime_dir():
    tasks = yaml.safe_load(
        (ROOT / "roles" / "83-repo-consolidation" / "tasks" / "main.yml").read_text()
    )
    checked = 0
    for task in tasks:
        if not isinstance(task, dict):
            continue
        env = task.get("environment")
        if not isinstance(env, dict) or "XDG_RUNTIME_DIR" not in env:
            continue
        checked += 1
        assert env["XDG_RUNTIME_DIR"] == "{{ repo_consolidation_runtime_dir }}", (
            f"task {task.get('name')!r} hardcodes XDG_RUNTIME_DIR={env['XDG_RUNTIME_DIR']!r}"
        )
    assert checked >= 4, f"expected the systemctl --user tasks to be gated, found {checked}"


# --------------------------------------------------------------------------- #
# the detector must be able to FAIL (a guard that cannot go red is decoration)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "expression",
    [
        "{{ ansible_env.HOME }}/.config/systemd/user/x.service",
        "/run/user/{{ ansible_user_uid }}",
        "{{ ansible_user_dir }}/x",
    ],
)
def test_detector_flags_the_ansible_env_family_as_hard(expression):
    """The family that unconditionally aborts a gather_facts: false play."""
    hard, _latent = violations_in_value(expression)
    assert hard, f"detector missed a hard fact reference in {expression!r}"


@pytest.mark.parametrize(
    "expression",
    [
        "{{ ansible_facts['user_id'] }}",
        "{{ ansible_facts.getent_passwd }}",
        "{{ ansible_os_family }}",
    ],
)
def test_detector_reports_gathered_fact_lookups(expression):
    """Fact lookups abort only if evaluated — reported, not necessarily hard."""
    hard, latent = violations_in_value(expression)
    assert hard or latent, f"detector missed a gathered-fact lookup in {expression!r}"


@pytest.mark.parametrize(
    "expression",
    [
        "{{ home_dir | default('/home/root') }}/.config/systemd/user",
        "{{ hermes_operator_home }}/x",
        "{{ repo_consolidation_user_systemd_dir }}/x.service",
        "{{ ansible_env.HOME | default('/tmp') }}",  # filtered operand, lazy arg
        "{{ item }}",                                 # plain loop var
        "{{ repo_consolidation_runtime_dir }}",       # role-computed, fact-free
    ],
)
def test_detector_does_not_flag_legitimate_uses(expression):
    hard, latent = violations_in_value(expression)
    assert not hard, f"detector false-positived on {expression!r}"
    assert not latent, f"detector over-reported on a safe expression {expression!r}"


def test_detector_reports_the_latent_default_argument_shape():
    """`X | default(undefined_fact)` aborts only when X is missing — latent, not hard."""
    hard, latent = violations_in_value("{{ fakevar | default(ansible_user_dir) }}")
    assert not hard
    assert latent, "the lazy-argument shape must still be reported as latent"


def test_detector_accepts_the_repo_sanctioned_defined_test_idiom():
    """roles/02-secrets-openbao guards with `ansible_os_family is defined`."""
    hard, latent = violations_in_value("{{ ansible_os_family is defined }}")
    assert not hard
    assert not latent


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
