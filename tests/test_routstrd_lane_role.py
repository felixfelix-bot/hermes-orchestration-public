#!/usr/bin/env python3
"""Contract tests for roles/51-routstrd-lane (config-as-code, not prose).

These assert the things the operator asked to be *persisted as infrastructure*:
the lane is a boot-enabled managed unit with the NEW wallet pinned, a stray
hand-started instance cannot start a second copy, the funding-guard cron is
restored (every 5 min, referencing the merchant-routing-engine script), and the
two retired balance collectors stay retired.

One of them is behavioural, not textual: the guard script is executed for real
against a port we hold ourselves and against a free port.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "51-routstrd-lane"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
HANDLERS = yaml.safe_load((ROLE / "handlers" / "main.yml").read_text())
UNIT = (ROLE / "templates" / "routstrd.service.j2").read_text()
GUARD = ROOT / "scripts" / "fleet" / "routstrd_lane_guard.sh"


# --------------------------------------------------------------------------- #
# gather_facts:false safety — the deploy-blocking bug this file pins shut
# --------------------------------------------------------------------------- #
# playbook-live-router.yml runs this role with `gather_facts: false`, so
# `ansible_user_dir` / `ansible_user_id` are UNDEFINED. Jinja evaluates a
# filter's default ARGUMENT eagerly, so
#     "{{ ansible_user_dir | default('/home/' + ansible_user_id) }}/x"
# raises "'ansible_user_id' is undefined" BEFORE `default` can return anything,
# and the play ABORTS. Because the two funding-guard stat tasks are the last
# things role 51 does, an abort there means the funding-guard cron is silently
# never restored — and everyone "fixes" it by deploying with --no-check (the
# banned hot-fix pattern) instead of by rendering under gather_facts:false.
#
# Regression: 37d6b55f ("target-user cleanup") rewrote both funding-guard
# defaults into that shape. Role 51's own sandbox test
# (tests/run_routstrd_lane_idempotency.sh) survived it only because it overrode
# the two vars with `lookup('env','HOME')` — i.e. the test was hiding the bug
# the defaults had.
#
# The safe form (already used by tasks/main.yml:175,186) puts the fact-only var
# in the FILTERED position, never in the argument:
#     "{{ ansible_user_id | default(lookup('env', 'USER')) }}"
FACT_ONLY_HOME_VARS = ("ansible_user_id", "ansible_user_dir")


def _default_call_args(value: str) -> list[str]:
    """The argument text of every `default(...)` call in a Jinja string."""
    out: list[str] = []
    pos = 0
    while (start := value.find("default(", pos)) != -1:
        depth, i = 1, start + len("default(")
        while i < len(value) and depth:
            depth += (value[i] == "(") - (value[i] == ")")
            i += 1
        out.append(value[start + len("default(") : i - 1])
        pos = i
    return out


def _eagerly_evaluated_home_vars(value: str) -> list[str]:
    """Fact-only vars that end up in a `default(...)` ARGUMENT (the bug)."""
    args = " ".join(_default_call_args(value))
    return [var for var in FACT_ONLY_HOME_VARS if var in args]


def _scalar_strings(obj, prefix: str = ""):
    """Yield (path, str) for every string scalar, so nested task specs are seen."""
    if isinstance(obj, str):
        yield prefix, obj
    elif isinstance(obj, dict):
        for key, val in obj.items():
            yield from _scalar_strings(val, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(obj, list):
        for idx, val in enumerate(obj):
            yield from _scalar_strings(val, f"{prefix}[{idx}]")


def render_default(value, variables=None):
    """Render a role value the way Ansible would with `gather_facts: false`.

    There are NO facts in the context — only the role's own vars plus the
    controller environment, which is exactly the deploy situation. Uses real
    jinja2 (what Ansible uses, with StrictUndefined, so an undefined fact raises
    the same error on the same line). Falls back to a dependency-free renderer
    covering the only two constructs this role uses, because the repo's default
    interpreter has no jinja2; anything it cannot resolve is an error, which is
    the same verdict.
    """
    variables = dict(variables if variables is not None else DEFAULTS)
    text = str(value)
    try:
        import jinja2
    except ModuleNotFoundError:  # pragma: no cover - depends on interpreter
        return _render_without_jinja2(text, variables)

    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    env.globals["lookup"] = (
        lambda kind, key, *rest: os.environ.get(key) if kind == "env" else None
    )
    out = text
    for _ in range(8):  # fixed point: a var may itself hold a template
        nxt = env.from_string(out).render(**variables)
        if nxt == out:
            break
        out = nxt
    return out


_ENV_LOOKUP = re.compile(r"\{\{\s*lookup\(\s*'env'\s*,\s*'([A-Za-z_][A-Za-z0-9_]*)'\s*\)\s*\}\}")
_BARE_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _render_without_jinja2(text: str, variables: dict) -> str:
    out = text
    for _ in range(8):
        nxt = _ENV_LOOKUP.sub(lambda m: os.environ.get(m.group(1), ""), out)
        nxt = _BARE_VAR.sub(lambda m: str(variables.get(m.group(1), m.group(0))), nxt)
        if nxt == out:
            break
        out = nxt
    assert "{{" not in out, (
        "value cannot be rendered with gather_facts:false "
        f"(undefined fact or unsupported expression): {out!r}"
    )
    return out


def _task(name_fragment: str) -> dict:
    for task in TASKS:
        if name_fragment.lower() in (task.get("name") or "").lower():
            return task
    raise AssertionError(f"no task matching {name_fragment!r}")


def _task_text(task: dict) -> str:
    return yaml.safe_dump(task)


# --------------------------------------------------------------------------- #
# layout
# --------------------------------------------------------------------------- #
def test_role_layout():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "handlers/main.yml",
        "templates/routstrd.service.j2",
        "README.md",
    ):
        assert (ROLE / rel).is_file(), f"missing {rel}"


def test_guard_script_is_installed_executable():
    assert GUARD.is_file()
    assert os.access(GUARD, os.X_OK), "guard must be executable (it is ExecStartPre)"


# --------------------------------------------------------------------------- #
# the service: managed, boot-enabled, user scope (same as zai_proxy)
# --------------------------------------------------------------------------- #
def test_unit_is_a_simple_restart_always_boot_enabled_service():
    assert "Type=simple" in UNIT
    assert "Restart=always" in UNIT
    assert "WantedBy=default.target" in UNIT


def test_service_type_matches_how_zai_proxy_is_managed():
    """User scope, like role 29's zai-proxy unit (documented choice, not drift)."""
    systemd_task = _task("Enable + start the routstrd buy lane")
    spec = systemd_task["ansible.builtin.systemd"]
    assert spec["scope"] == "user"
    assert spec["enabled"] is True, "boot-enabled"
    assert spec["state"] == "started"
    zai_defaults = yaml.safe_load(
        (ROOT / "roles" / "29-live-router" / "defaults" / "main.yml").read_text()
    )
    assert zai_defaults["proxy_user_systemd_dir"].endswith(".config/systemd/user")
    assert DEFAULTS["routstrd_lane_user_systemd_dir"].endswith(".config/systemd/user")


def test_unit_runs_the_daemon_entrypoint_not_the_forking_cli():
    """`routstrd start` double-forks: Type=simple would see the parent exit."""
    assert "routstrd_lane_daemon_entry" in UNIT
    assert "daemon/index.js" in DEFAULTS["routstrd_lane_daemon_entry_fallback"]
    assert not re.search(r"ExecStart=.*routstrd\s+start", UNIT)


def test_restart_is_bounded():
    """Unbounded Restart=always is what produced the 27753-counter park."""
    assert "StartLimitIntervalSec={{ routstrd_lane_start_limit_interval_s }}" in UNIT
    assert "StartLimitBurst={{ routstrd_lane_start_limit_burst }}" in UNIT
    assert int(DEFAULTS["routstrd_lane_start_limit_burst"]) > 0


# --------------------------------------------------------------------------- #
# the wallet — the bug this pins shut
# --------------------------------------------------------------------------- #
def test_unit_pins_the_new_wallet_explicitly():
    assert "Environment=ROUTSTRD_WALLET_DIR=%h/.routstrd/wallet" in UNIT
    assert "Environment=ROUTSTRD_DIR=%h/.routstrd" in UNIT
    assert "Environment=HOME=%h" in UNIT


def test_no_legacy_wallet_path_anywhere_in_the_role():
    blob = UNIT + (ROLE / "defaults" / "main.yml").read_text() + yaml.safe_dump(TASKS)
    # ~/.cocod may only be *mentioned* in comments; it must never be a value.
    assert ".cocod/wallet" not in blob
    assert "ROUTSTRD_WALLET_DIR=%h/.cocod" not in blob
    assert DEFAULTS["routstrd_lane_wallet_dir"].endswith("/.routstrd/wallet")
    assert DEFAULTS["routstrd_lane_config_dir"].endswith("/.routstrd")


def test_role_ensures_the_wallet_dir_and_daemon_presence_gate():
    wallet = _task("Ensure the pinned wallet dir exists")
    assert wallet["ansible.builtin.file"]["path"] == "{{ routstrd_lane_wallet_dir }}"
    assert wallet["ansible.builtin.file"]["state"] == "directory"
    assert wallet["ansible.builtin.file"]["mode"] == "0700"
    # the per-node gate must key off the daemon itself, not a hardcoded host
    stat_task = _task("Stat the lane's runtime pieces")
    looped = stat_task["ansible.builtin.stat"]["path"]
    assert looped == "{{ item }}"
    assert "{{ routstrd_lane_daemon_entry }}" in stat_task["loop"]
    assert "{{ routstrd_lane_bun_bin }}" in stat_task["loop"]
    assert "{{ routstrd_lane_config_dir }}/config.json" in stat_task["loop"]


# --------------------------------------------------------------------------- #
# mount ordering — resolved, never guessed
# --------------------------------------------------------------------------- #
def test_unit_pins_the_resolved_mount():
    assert "RequiresMountsFor={{ routstrd_lane_bun_mount }}" in UNIT
    assert "{{ routstrd_lane_bun_real }}" in UNIT


def test_mount_is_resolved_with_readlink_and_findmnt():
    probe = _task("Probe the toolchain backing ~/.bun")
    cmd = probe["ansible.builtin.shell"]["cmd"]
    assert "readlink -f" in cmd and "findmnt" in cmd
    assert probe.get("check_mode") is False, "a pure read must also run under --check"
    assert probe["changed_when"] is False
    # fallbacks exist only for the unresolved case
    assert DEFAULTS["routstrd_lane_mount_fallback"].startswith("/")


def test_linger_is_handled_so_it_really_comes_back_after_reboot():
    assert "loginctl" in yaml.safe_dump(_task("Check linger status"))


# --------------------------------------------------------------------------- #
# single instance — the stray cannot be joined
# --------------------------------------------------------------------------- #
def test_unit_refuses_to_start_a_second_instance():
    assert "ExecStartPre={{ routstrd_lane_guard_script }}" in UNIT
    assert DEFAULTS["routstrd_lane_reclaim_stray"] is False, "killing must be opt-in"


def test_guard_refuses_foreign_holders_and_never_kills_blindly():
    text = GUARD.read_text()
    assert "REFUSING to start a second routstrd instance" in text
    assert "exit 3" in text
    # reclaim is cmdline-checked
    assert "looks_like_lane" in text
    assert "/proc/$1/cgroup" in text


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_guard(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(GUARD), *args], capture_output=True, text=True, timeout=60
    )


def test_guard_is_behaviourally_correct():
    """Real behaviour: free port passes, a held port is refused with the pid."""
    # 1. free port -> go ahead
    free = _run_guard("--check", "--port", str(_free_port()))
    assert free.returncode == 0, free.stdout + free.stderr
    assert "free" in free.stdout.lower() or "free" in free.stderr.lower()

    # 2. hold a port ourselves (the hand-started-stray case) -> refuse, name the pid
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        held = _run_guard("--check", "--port", str(port))
        assert held.returncode == 3, held.stdout + held.stderr
        assert str(os.getpid()) in (held.stdout + held.stderr)
        assert "REFUSING" in (held.stdout + held.stderr)

        # 3. --reclaim --dry-run must never kill our test process
        dry = _run_guard("--reclaim", "--dry-run", "--port", str(port))
        assert "NOT killing" in (dry.stdout + dry.stderr)
        assert dry.returncode == 3
    finally:
        srv.close()


def test_cli_rejects_junk():
    assert _run_guard("--port", "not-a-port").returncode == 2


# --------------------------------------------------------------------------- #
# the funding guard cron — restored, via the repo's existing mechanism
# --------------------------------------------------------------------------- #
def _cron_tasks() -> list[dict]:
    return [t for t in TASKS if "ansible.builtin.cron" in t]


def test_exactly_one_cron_entry_and_it_is_the_funding_guard():
    crons = _cron_tasks()
    assert len(crons) == 1, "one restored entry only"
    cron = crons[0]
    spec = cron["ansible.builtin.cron"]
    assert spec["name"] == "{{ routstrd_funding_guard_name }}"
    assert DEFAULTS["routstrd_funding_guard_name"] == "routstrd-funding-guard"
    assert DEFAULTS["routstrd_funding_guard_schedule"] == "*/5 * * * *"
    for field, idx in (("minute", 0), ("hour", 1), ("day", 2), ("month", 3), ("weekday", 4)):
        assert spec[field] == f"{{{{ routstrd_funding_guard_schedule.split()[{idx}] }}}}"
    assert spec["state"] == "present"
    assert "routstrd_funding_guard_script" in spec["job"]
    assert "routstrd_funding_guard_log" in spec["job"]
    assert spec["job"].endswith("2>&1")


def test_no_default_passes_a_fact_only_home_var_as_its_argument():
    """The deploy-blocking shape: a fact-only var as a `default(...)` ARGUMENT.

    `default`'s argument is evaluated eagerly, so it raises before the fallback
    can apply. Scans every string scalar in the role's defaults AND tasks, so a
    future edit cannot reintroduce it in either place.
    """
    offenders: dict[str, list[str]] = {}
    for rel in ("defaults/main.yml", "tasks/main.yml"):
        doc = yaml.safe_load((ROLE / rel).read_text())
        for path, text in _scalar_strings(doc):
            bad = _eagerly_evaluated_home_vars(text)
            if bad:
                offenders[f"{rel}:{path}"] = bad
    assert not offenders, (
        "default() arguments are evaluated eagerly and these facts are undefined "
        f"under gather_facts:false: {offenders} — use "
        "\"{{ ansible_user_id | default(lookup('env', 'USER')) }}\" or "
        "\"{{ lookup('env', 'HOME') }}\""
    )


def test_every_role_default_renders_with_gather_facts_false(monkeypatch, tmp_path):
    """Whole-file guard: no defaults value may be unrenderable without facts."""
    monkeypatch.setenv("HOME", str(tmp_path / "sandbox-home"))
    unrenderable = [key for key, val in DEFAULTS.items() if isinstance(val, str)
                    and "{{" in render_default(val)]
    assert not unrenderable, f"these defaults never render: {unrenderable}"


def test_funding_guard_paths_resolve_under_home_with_gather_facts_false(
    monkeypatch, tmp_path
):
    """The two vars must render with NO facts, under whatever HOME is set.

    On master they raised "'ansible_user_id' is undefined" — verbatim the
    ansible failure that aborts the play before the cron-restore task.
    """
    home = tmp_path / "sandbox-home"
    monkeypatch.setenv("HOME", str(home))
    script = render_default(DEFAULTS["routstrd_funding_guard_script"])
    log = render_default(DEFAULTS["routstrd_funding_guard_log"])
    assert script == f"{home}/merchant-routing-engine/scripts/routstrd_funding_guard.py"
    assert log == f"{home}/merchant-routing-engine/logs/routstrd_funding_guard.log"
    # the crontab job the role writes must carry those same rendered paths
    assert DEFAULTS["routstrd_funding_guard_name"] == "routstrd-funding-guard"
    job = _cron_tasks()[0]["ansible.builtin.cron"]["job"]
    rendered_job = render_default(job)
    assert script in rendered_job and log in rendered_job



def test_guard_script_is_referenced_never_duplicated():
    """It lives in merchant-routing-engine; this repo must not vendor a copy."""
    for path in (ROOT / "scripts").rglob("routstrd_funding_guard*"):
        pytest.fail(f"funding guard must not be copied into this repo: {path}")
    assert not (ROOT / "roles" / "51-routstrd-lane" / "files").exists()


def test_cron_is_gated_on_the_script_existing_and_on_the_test_gate():
    cron = _cron_tasks()[0]
    when = yaml.safe_dump(cron["when"])
    assert "routstrd_funding_guard_stat.stat.exists" in when
    assert "routstrd_lane_manage_crontab" in when, "sandbox must not touch the real crontab"
    stat = _task("Stat the funding guard")
    assert stat["ansible.builtin.stat"]["path"] == "{{ routstrd_funding_guard_script }}"


def test_uses_the_repos_existing_cron_mechanism():
    """Builtin cron module + stable name (like role 46), not a new bespoke file."""
    role46 = (ROOT / "roles" / "46-cron-dispatcher" / "tasks" / "main.yml").read_text()
    assert "ansible.builtin.cron" in role46 or "  cron:" in role46
    role_blob = yaml.safe_dump(TASKS) + (ROLE / "defaults" / "main.yml").read_text()
    assert "cron_desired_state" not in role_blob, "that converges Hermes jobs.json, not the crontab"
    assert "ensure_cron.py" not in role_blob


def test_the_two_balance_collectors_are_left_retired():
    assert DEFAULTS["routstrd_retired_cron_collectors"] == [
        "routstr-balance-collector",
        "routstrd-balance-collector",
    ]
    # nothing in the role may schedule them (the defaults only *document* the
    # retirement, which is why the defaults file is excluded from this scan)
    blob = yaml.safe_dump(TASKS) + UNIT
    for collector in ("routstr_balance_cron.sh", "routstrd_balance_cron.sh"):
        assert collector not in blob, f"{collector} must stay retired"
    assert _task("Record that the two balance collectors stay retired")

    # the retirement is *recorded* in the tracked fleet state (state/crontab.txt
    # is gitignored — it is a live snapshot, and hand-editing it would be
    # inventing a mechanism, so the role must never write it)
    assert "crontab.txt" not in blob
    parked = json.loads((ROOT / "state" / "fleet" / "routstr_parked.json").read_text())
    assert parked["still_retired_crons"] == [
        "routstr-balance-collector",
        "routstrd-balance-collector",
    ]


def test_hermes_profiles_cron_desired_state_is_not_touched_by_this_role():
    desired = json.loads((ROOT / "state" / "fleet" / "cron_desired_state.json").read_text())
    names = {j.get("name") for j in desired["jobs"].values()}
    assert "routstrd-funding-guard" not in names


# --------------------------------------------------------------------------- #
# playbooks + the park record
# --------------------------------------------------------------------------- #
def test_role_is_wired_into_the_router_adjacent_playbook():
    plays = yaml.safe_load((ROOT / "playbook-live-router.yml").read_text())
    roles: list[str] = []
    for play in plays:
        roles += list(play.get("roles") or [])
    assert "51-routstrd-lane" in roles
    assert "29-live-router" in roles, "the lane belongs with the router it serves"


def test_role_is_wired_into_the_full_converge_for_managers():
    plays = yaml.safe_load((ROOT / "playbook.yml").read_text())
    manager_roles: list[str] = []
    for play in plays:
        if play.get("hosts") == "managers":
            manager_roles += list(play.get("roles") or [])
    assert "51-routstrd-lane" in manager_roles


def test_park_record_unparks_routstrd_service_only():
    parked = json.loads((ROOT / "state" / "fleet" / "routstr_parked.json").read_text())
    assert "routstrd.service" not in parked["disabled_units"]
    assert set(parked["disabled_units"]) == {
        "routstr-tunnel.service",
        "routstr-forward-tunnel.service",
    }
    unparked = {u["unit"]: u for u in parked["unparked"]}
    assert unparked["routstrd.service"]["owned_by"] == "roles/51-routstrd-lane"
    assert "routstrd-funding-guard" in parked["restored_crons"]
    assert parked["still_retired_crons"] == [
        "routstr-balance-collector",
        "routstrd-balance-collector",
    ]


def test_handlers_cannot_bounce_the_production_lane_from_a_sandbox():
    for handler in HANDLERS:
        assert handler.get("when") == "routstrd_lane_manage_service | bool", (
            "handler must be gated or a sandbox test would restart the real unit"
        )


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
