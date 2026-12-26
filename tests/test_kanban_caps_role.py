#!/usr/bin/env python3
"""Role 20-kanban-boards owns the dispatcher's own caps (t_807d2ba9).

Before 2026-10-10 `kanban.max_spawn`, `kanban.max_in_progress` and
`kanban.max_in_progress_per_profile` existed only as live edits in
~/.hermes/profiles/manager/config.yaml: no role set them, so a converge could not
restore them, and the global ~/.hermes/config.yaml carried a DIFFERENT value set.

Two things must hold, so there are two kinds of test here:
  * the role declares the caps and applies them idempotently (mechanism), and
  * the role is the ONLY writer, wired into the manager play (no silent second
    authority that could disagree with it again).
"""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "20-kanban-boards"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
CAPS = {
    "max_in_progress": 6,
    "max_spawn": 4,
    "max_in_progress_per_profile": 2,
}


def _pin_task() -> dict:
    for t in TASKS:
        if isinstance(t, dict) and "Pin the kanban dispatch caps" in str(t.get("name", "")):
            return t
    raise AssertionError("role 20 has no task pinning the kanban dispatch caps")


# --- declaration -------------------------------------------------------------

def test_defaults_declare_every_cap():
    for key, want in CAPS.items():
        var = f"kanban_{key}"
        assert var in DEFAULTS, f"{var} missing from role defaults"
        assert DEFAULTS[var] == want, f"{var} drifted from the live manager value"


def test_caps_apply_to_the_manager_profile():
    assert DEFAULTS.get("kanban_caps_profile") == "manager"


def test_pin_task_guards_on_the_profile_config_existing():
    """Caps are a manager-node concern; a worker node without the profile is a no-op."""
    pin = _pin_task()
    assert "kanban_caps_cfg.stat.exists" in str(pin.get("when"))
    stat_tasks = [t for t in TASKS if isinstance(t, dict)
                  and "ansible.builtin.stat" in t]
    assert any("profiles/{{ kanban_caps_profile }}/config.yaml"
               in str(t["ansible.builtin.stat"].get("path")) for t in stat_tasks), \
        "role 20 must stat the manager profile config before pinning caps"


def test_pin_task_is_read_then_set_so_it_is_idempotent():
    """`hermes config set` rewrites the file even on a no-op; changed_when must
    key off an explicit SET line, or every converge reports a false change."""
    body = _pin_task()["ansible.builtin.shell"]
    assert "config get" in body and "config set" in body
    assert 'changed_when' in _pin_task()
    assert "SET " in _pin_task()["changed_when"]


def test_every_cap_is_applied():
    body = _pin_task()["ansible.builtin.shell"]
    for key in CAPS:
        assert f"kanban_{key}" in body, f"{key} is declared but never applied"


def test_pin_task_fails_closed_on_missing_sentinel():
    """Review round-1 nit (t_807d2ba9): `failed_when: false` blanket-suppressed
    failure, so a `set -eu` abort mid-loop (dead hermes bin, a config set that
    dies) exited nonzero yet read as ok, and the play continued with the caps
    NOT pinned. Fail closed instead: the KANBAN_CAPS_DONE sentinel is printed
    only after the loop completes, so its absence is exactly the shell dying
    early — the task must key its failure on the missing sentinel."""
    pin = _pin_task()
    fw = str(pin.get("failed_when"))
    assert fw != "False", "caps pin task blanket-suppresses failure (failed_when: false)"
    assert "KANBAN_CAPS_DONE" in fw, "failure must key off the KANBAN_CAPS_DONE sentinel"
    assert "not in" in fw, "the task fails when the sentinel is MISSING, not when present"


# --- mechanism: run the role's real shell body against a stub hermes CLI ------
#
# This is the cheapest honest proof that the read-then-set logic is idempotent
# and drift-restoring. It exercises the exact body in the task, with the jinja
# substitutions ansible would make, against a fake CLI that stores values in a
# flat file. (Verified out-of-band against the real CLI on a copy of the live
# manager config: no-op converge -> no SET lines, drifted config -> restored.)

STUB = """#!/usr/bin/env bash
# config <get|set> --profile <p> <key> [value]
verb=$2; key=$5; value=$6
case "$verb" in
  get) grep -m1 "^${key}=" "$STUB_STATE" 2>/dev/null | cut -d= -f2- ;;
  set) grep -v "^${key}=" "$STUB_STATE" > "$STUB_STATE.tmp" 2>/dev/null || true
       echo "${key}=${value}" >> "$STUB_STATE.tmp"; mv "$STUB_STATE.tmp" "$STUB_STATE" ;;
esac
"""


def _render(tmp_path: Path) -> tuple[Path, Path]:
    stub = tmp_path / "hermes"
    stub.write_text(STUB)
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    state = tmp_path / "state"
    state.write_text("")
    body = _pin_task()["ansible.builtin.shell"]
    body = (body.replace("{{ hermes_bin }}", str(stub))
                .replace("{{ kanban_caps_profile }}", DEFAULTS["kanban_caps_profile"]))
    for key in CAPS:
        body = body.replace("{{ kanban_" + key + " }}", str(DEFAULTS[f"kanban_{key}"]))
    assert "{{" not in body, "unrendered jinja left in the shell body"
    script = tmp_path / "run.sh"
    script.write_text(body)
    return script, state


def _run(script: Path, state: Path, tmp_path: Path) -> str:
    env = dict(os.environ, STUB_STATE=str(state), HERMES_HOME=str(tmp_path))
    out = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                         env=env, timeout=60)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_mechanism_sets_then_is_idempotent(tmp_path):
    script, state = _render(tmp_path)
    first = _run(script, state, tmp_path)
    for key in CAPS:
        assert f"SET kanban.{key}" in first, first
    stored = dict(l.split("=", 1) for l in state.read_text().splitlines() if l)
    assert {k: int(v) for k, v in stored.items()} == {
        f"kanban.{k}": v for k, v in CAPS.items()}

    second = _run(script, state, tmp_path)
    assert "SET " not in second, f"second converge must be a no-op, got: {second}"
    assert "KANBAN_CAPS_DONE" in second


def test_mechanism_restores_drift(tmp_path):
    script, state = _render(tmp_path)
    _run(script, state, tmp_path)
    state.write_text(state.read_text().replace("kanban.max_spawn=4",
                                               "kanban.max_spawn=99"))
    out = _run(script, state, tmp_path)
    assert "SET kanban.max_spawn 99 -> 4" in out, out
    assert "kanban.max_spawn=4" in state.read_text()


# --- no second authority -----------------------------------------------------

def test_role_20_is_the_only_writer_of_kanban_caps():
    """A second writer is how the drift started: two value sets, no declared owner."""
    needle = "kanban.max_in_progress"
    offenders = []
    for path in list(ROOT.glob("roles/**/tasks/*.yml")) + list(ROOT.glob("playbook*.yml")):
        if path.parts[len(ROOT.parts)] == "roles" and path.parts[len(ROOT.parts) + 1] \
                == "20-kanban-boards":
            continue
        text = path.read_text()
        if needle in text or "kanban.max_spawn" in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, (
        "these config-as-code writers also set the kanban dispatch caps: "
        f"{offenders} — keep role 20-kanban-boards the single owner"
    )


def test_role_20_runs_in_the_manager_play():
    play = (ROOT / "playbook.yml").read_text()
    block = play.split("20-kanban-boards")[0]
    assert block.rstrip().endswith("-"), "role 20 must be a list entry in playbook.yml"
    assert "hosts: managers" in block, "the caps role must run on manager nodes only"


if __name__ == "__main__":
    import subprocess as sp
    raise SystemExit(sp.call(["python3", "-m", "pytest", "-q", __file__]))
