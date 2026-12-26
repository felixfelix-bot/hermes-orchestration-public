#!/usr/bin/env python3
"""Role 23's journal_mode guard must never fail the play on a config it cannot write.

2026-10-11 (t_98ef1155, measured on node-a): the guard was an
`ansible.builtin.shell` with `set -e` looping over
"$HOME"/.hermes/profiles/*/config.yaml. `~/.hermes/profiles/local-secure` is
root:root 0755 (created 00:13 by a root-run process), so the `>> "$f"` append
died with `Permission denied` and took the ENTIRE node playbook with it
(`rc=2`, `PLAY RECAP ... failed=1`). `shell` tasks are `skipping:` under
`--check`, so check mode never saw it — the failure only ever appears on the
apply leg, after the units/timers/policies have already been installed.

Contract asserted here:
  1. no `set -e` in the loop — one unwritable/unreadable profile must not abort
     the play;
  2. an explicit `-r`/`-w` pre-flight with a `WARN:` line naming the file and
     the user, so a profile that could NOT be checked is *surfaced* instead of
     being silently reported `ok`;
  3. a machine-readable census (`changed=N skipped=M`) and an honest
     `changed_when` (changed only when a file was really modified);
  4. the behaviour is EXECUTED, not merely grepped: the script body is run
     against a temp `$HOME` fixture holding a read-only profile config (the
     node-a shape), asserting rc=0, the read-only file untouched, the
     writable ones actually carrying the key, and idempotency on a re-run.

Same class, same role: the manager WAL canary appends to
`profiles/manager/config.yaml` with `set -e` too — it gets the same guard.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE_TASKS = ROOT / "roles" / "23-state-health" / "tasks" / "main.yml"
TASKS = yaml.safe_load(ROLE_TASKS.read_text())

GUARD_NAME = "Ensure database.journal_mode=delete in global + profile configs"
CANARY_NAME = "Canary — manager profile database.journal_mode=wal on opted-in nodes"


def _task(name: str) -> dict:
    for task in TASKS:
        if isinstance(task, dict) and task.get("name") == name:
            return task
    raise AssertionError(f"task {name!r} not found in role 23")


GUARD = _task(GUARD_NAME)


def _script(task: dict) -> str:
    for key in ("ansible.builtin.shell", "shell"):
        if key in task:
            return task[key]
    raise AssertionError(f"task {task.get('name')!r} is not a shell task")


GUARD_SCRIPT = _script(GUARD)


# ── 1. text invariants ──────────────────────────────────────────────────────

def test_guard_does_not_abort_on_the_first_bad_file():
    """`set -e` + `>> "$f"` = the whole play dies on profile #1 the ansible user
    cannot write. The loop must survive a single failing target."""
    assert "set -e" not in GUARD_SCRIPT, (
        "the guard must not use `set -e`: one non-writable profile config then "
        "aborts the entire node playbook (t_98ef1155)"
    )


def test_guard_preflights_readability_and_writability():
    """The failure is a permission error; checking first turns a fatal `rc=2`
    into a skip. `-r` catches the grep-impossible case, `-w` the node-a one."""
    assert '-r "$f"' in GUARD_SCRIPT, "the guard must skip unreadable configs"
    assert '-w "$f"' in GUARD_SCRIPT, "the guard must skip non-writable configs"


def test_guard_warns_naming_file_and_user_instead_of_claiming_success():
    warn_lines = [ln for ln in GUARD_SCRIPT.splitlines()
                  if "WARN:" in ln and "writ" in ln.lower()]
    assert warn_lines, "a skipped config must produce an explicit WARN line"
    joined = "\n".join(warn_lines)
    assert "$f" in joined, "the WARN must name the config it skipped"
    assert "id -un" in joined, "the WARN must name the user that could not write it"
    for line in warn_lines:
        assert "continue" not in line.split("WARN:", 1)[0], "WARN must be reachable"


def test_guard_reports_a_census_and_changed_is_honest():
    """Task output must carry the census (skips visible in the recap/verbose
    run), and `changed_when` must not light up when nothing was written."""
    assert "unchecked=" in GUARD_SCRIPT, (
        "the guard must count every profile it could not examine/write, under a "
        "name that says so — `skipped=` hid the fact that these were NOT checked"
    )
    assert "manual=" in GUARD_SCRIPT, (
        "a `database:`-block-without-journal_mode profile is unchecked too and "
        "must be counted, not just mentioned on stderr"
    )
    assert "changed=${changed}" in GUARD_SCRIPT, "the guard must report changed=N"
    changed_when = GUARD.get("changed_when")
    assert isinstance(changed_when, str) and "stdout" in changed_when, (
        f"changed_when must derive from the shell's own census, got: {changed_when!r}"
    )
    assert "changed=1" in changed_when, (
        f"changed_when must require an actual modification, got: {changed_when!r}"
    )
    assert changed_when.strip() not in ("true", "1"), "changed_when must not be hardcoded"


def test_guard_counts_a_dangling_symlink_instead_of_dropping_it():
    """`[ -f "$f" ] || continue` silently drops a dangling-symlink config.yaml:
    no WARN, no census entry, and the play still reports `ok` (review round 2)."""
    symlink_branch = GUARD_SCRIPT.split('[ -f "$f" ] || continue', 1)[0]
    assert "-L \"$f\"" in symlink_branch and "unchecked=$((unchecked+1))" in symlink_branch, (
        f"a dangling symlink must be WARNed and counted, not dropped: {symlink_branch!r}"
    )


def test_guard_manual_bucket_does_not_require_writability():
    """The `database:`-without-`journal_mode` branch must sit ABOVE the `-w`
    check and stay its own bucket: such a profile needs a human whether or not
    the file is writable, and counting it as `unchecked` would misreport it."""
    manual_at = GUARD_SCRIPT.index("manual=$((manual+1))")
    write_at = GUARD_SCRIPT.index('-w "$f"')
    assert manual_at < write_at, (
        "the manual branch must not be gated behind the writability check"
    )


def test_guard_manual_warn_is_stdout_and_counted():
    """The pre-existing `database:`-without-`journal_mode` branch went to stderr,
    so the census under-reported profiles that were NOT checked (found in review
    round 1). It must go to stdout like the other WARNs and bump `manual`."""
    branch = GUARD_SCRIPT.split("grep -q '^database:'", 1)[1].split("fi", 1)[0]
    assert ">&2" not in branch, (
        f"the manual WARN must be on stdout so the census/report sees it: {branch!r}"
    )
    assert "manual=$((manual+1))" in branch, (
        f"the manual branch must increment the counter: {branch!r}"
    )


def test_guard_task_is_actually_enabled_and_present():
    """Executing the shell body proves nothing if the TASK is disabled: a
    one-line `when: false` / `tags: never` / `become: true` would keep the whole
    test file green while the guard never runs on a converge (review round 1).

    Review round 2 pointed out the hidden holes: `delegate_to`, `connection`,
    `environment` (e.g. a different HOME), `run_once`, `ignore_errors`+`failed_when`
    and `no_log` neuter or hide the guard just as effectively. Asserted by
    key-absence on an allowlist basis, so a NEW innocent key does not fail this
    test while every known neutering key does."""
    allowed = {"name", "ansible.builtin.shell", "shell", "register", "changed_when"}
    extra = set(GUARD) - allowed
    assert not extra, (
        f"the guard task gained unexpected task keywords {sorted(extra)} — "
        f"`delegate_to`/`connection`/`environment`/`run_once`/`no_log` would "
        f"silently neuter or hide it. Add the key to the allowlist only after "
        f"confirming it cannot disable or hide the guard."
    )
    assert GUARD.get("register") == "state_journal_guard", "the register must stay wired"


def test_warn_surfacing_tasks_guard_register_definedness():
    """The debug tasks read `.stdout` off a register: if the guard task is ever
    conditionally skipped the register is undefined and the play dies on the
    report task instead (review round 1).

    Round 2: only the journal report tasks are in scope (an unrelated future
    debug task must not trip this), and the condition list must be EXACTLY the
    three terms — otherwise `... and false` appended to the `when` would keep
    the test green while the report never prints."""
    registers = ("state_journal_guard", "state_journal_canary", "state_journal_warnlog")
    scoped = []
    for task in TASKS:
        if not isinstance(task, dict) or "ansible.builtin.debug" not in task:
            continue
        blob = yaml.safe_dump(task)
        if not any(r in blob for r in registers):
            continue  # not a journal report task — out of scope
        scoped.append(task)
        cond = task.get("when")
        conds = cond if isinstance(cond, list) else [cond]
        joined = " ".join(str(c) for c in conds)
        register = next(r for r in registers if r in joined)
        assert conds == [
            f"{register} is defined",
            f"{register}.stdout is defined",
            f"'{'WARN:'}' in {register}.stdout",
        ], f"the report condition must be exactly the three terms, got: {cond!r}"
    assert scoped, "the journal report tasks must still exist"


def test_skipped_profiles_are_surfaced_after_the_guard():
    """`stdout` of a successful shell task is invisible without -v, so a skip
    would read as a plain `ok`. A follow-up task must echo the WARN lines."""
    idx = next(i for i, t in enumerate(TASKS) if t is GUARD)
    follow = [t for t in TASKS[idx + 1:] if isinstance(t, dict)]
    surfacers = [t for t in follow
                 if "state_journal_guard" in yaml.safe_dump(t)
                 and "WARN" in yaml.safe_dump(t)]
    assert surfacers, (
        "a task after the guard must echo state_journal_guard's WARN lines, so "
        "an unchecked profile is visible in the play output"
    )


def test_guard_appends_the_same_block_as_before():
    """The fix is a permission guard, not a semantic change: the DELETE-mode
    append stays byte-identical (role 23's stated purpose)."""
    assert "database:\\n  journal_mode: delete" in GUARD_SCRIPT


def test_canary_has_the_same_writability_guard():
    """The manager WAL canary writes profiles/manager/config.yaml with `set -e`
    as well; the same root-owned-profile shape would abort the play there."""
    canary = _script(_task(CANARY_NAME))
    assert "set -e" not in canary, "the canary must not use `set -e`"
    assert '-w "$f"' in canary, "the canary must skip a non-writable manager config"


def test_canary_preserves_the_config_mode_and_owner():
    """A bare `mv "$tmp" "$f"` replaces the manager config with the mktemp file
    (0600, ansible-owned), silently stripping the profile config's permissions
    (review round 2). `cp "$tmp" "$f"` writes through the ORIGINAL inode, so the
    mode/owner survive — and unlike `cat "$tmp" > "$f"` or `chmod --reference`,
    neither of which ansible's argument splitter accepts inside a shell block, it
    keeps `playbook-node.yml --syntax-check` green.
    """
    canary = _script(_task(CANARY_NAME))
    assert 'cp "$tmp" "$f"' in canary, (
        "the canary must copy the new bytes through the original inode"
    )
    assert 'mv "$tmp" "$f"' not in canary, (
        "the canary must not mv a 0600 temp over the manager config"
    )
    assert canary.count("mktemp") == 1, "one temp, one code path"


def test_shell_comments_carry_no_apostrophes():
    """Ansible splits a whole shell block as one argument list, so a lone
    apostrophe in a shell COMMENT kills the playbook load with
    `Error loading tasks: failed at splitting arguments`. That is not
    hypothetical: `mv` -> `cp` plus a comment reading "mktemp's 0600 file"
    broke `ansible-playbook --syntax-check playbook-node.yml` (rc=4) while every
    test in this file stayed green (found in review round 2). Command lines may
    legitimately carry an odd count (`tr -d "\"' "`), so only comments are
    asserted here; `scripts/ci/check_playbooks.sh` owns the full syntax check.
    """
    for task in TASKS:
        if not isinstance(task, dict) or not ({"ansible.builtin.shell", "shell"} & set(task)):
            continue  # not a shell task — nothing to split
        for line in _script(task).splitlines():
            if line.lstrip().startswith("#"):
                assert "'" not in line, (
                    f"{task.get('name')!r}: apostrophe in a shell comment — "
                    f"ansible cannot split this block: {line!r}"
                )


# ── 2. execute the guard against a fixture $HOME (the node-a shape) ────────

pytestmark_root = pytest.mark.skipif(
    os.geteuid() == 0,
    reason="root ignores the file modes the fixture relies on",
)


def _write_profile(home: Path, name: str, body: str, mode: int) -> Path:
    d = home / ".hermes" / "profiles" / name
    d.mkdir(parents=True)
    f = d / "config.yaml"
    f.write_text(body)
    f.chmod(mode)
    return f


def _fingerprint(path: Path) -> tuple:
    """size + mtime_ns + sha256 — sha256 only when the file is readable, since
    the write-only fixture cannot be read back even by the test process."""
    st = path.stat()
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except PermissionError:
        digest = None
    return (st.st_size, st.st_mtime_ns, digest)


def _run_guard(home: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, HOME=str(home))
    return subprocess.run(["sh", "-c", GUARD_SCRIPT], env=env, cwd=str(home),
                          capture_output=True, text=True, timeout=60)


@pytestmark_root
def test_guard_runs_past_a_read_only_profile_config(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    global_cfg = home / ".hermes" / "config.yaml"
    global_cfg.write_text("provider: zai\n")

    writable = _write_profile(home, "aaa-writable", "profile: aaa\n", 0o644)
    # node-a's local-secure: root-owned 0644 — readable, NOT writable
    readonly = _write_profile(home, "local-secure", "profile: local-secure\n", 0o444)
    # and the harsher shape: write-only, so even reading it is impossible
    unreadable = _write_profile(home, "nnn-unreadable", "profile: nnn\n", 0o200)

    before = {p: _fingerprint(p) for p in (global_cfg, writable, readonly, unreadable)}

    proc = _run_guard(home)
    assert proc.returncode == 0, (
        f"the guard must exit 0 on a non-writable config, got rc="
        f"{proc.returncode}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )

    # the two configs it could write got the key...
    for path in (global_cfg, writable):
        parsed = yaml.safe_load(path.read_text())
        assert parsed["database"]["journal_mode"] == "delete", (
            f"{path.name} should carry journal_mode=delete, got: {path.read_text()!r}"
        )
        assert _fingerprint(path) != before[path], f"{path.name} must have been modified"

    # ...and the two it could not stay byte-identical
    assert _fingerprint(readonly) == before[readonly], "the read-only config must be untouched"
    assert _fingerprint(unreadable) == before[unreadable], "the unreadable config must be untouched"

    assert "changed=1" in proc.stdout, f"census must report the write: {proc.stdout!r}"
    assert "unchecked=2" in proc.stdout, (
        f"census must report BOTH profiles it could not check: {proc.stdout!r}"
    )
    for path in (readonly, unreadable):
        assert str(path) in proc.stdout, (
            f"the skipped config {path} must be named in the guard output: {proc.stdout!r}"
        )
    assert "WARN:" in proc.stdout, "a skipped config must be surfaced as a WARN"


@pytestmark_root
def test_guard_is_idempotent_and_still_reports_the_skip(tmp_path):
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / "config.yaml").write_text("provider: zai\n")
    writable = _write_profile(home, "aaa-writable", "profile: aaa\n", 0o644)
    readonly = _write_profile(home, "local-secure", "profile: local-secure\n", 0o444)

    assert _run_guard(home).returncode == 0
    settled = {p: _fingerprint(p) for p in (writable, readonly)}

    second = _run_guard(home)
    assert second.returncode == 0
    assert "changed=0" in second.stdout, (
        f"a re-run must not claim a change: {second.stdout!r}"
    )
    assert "unchecked=1" in second.stdout, (
        f"the skip is per-run truth and must not be masked by idempotency: {second.stdout!r}"
    )
    for path in (writable, readonly):
        assert _fingerprint(path) == settled[path], f"{path.name} modified on the second run"


@pytestmark_root
def test_guard_counts_a_write_only_manual_profile_as_manual_not_unchecked(tmp_path):
    """A `database:` block without `journal_mode` on a NON-writable config is the
    overlap case: it must land in `manual` (a human must act regardless) and not
    be double-counted into `unchecked` (review round 2, question 1)."""
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / "config.yaml").write_text("provider: zai\n")
    manual_ro = _write_profile(home, "mmm-manual", "database:\n  path: /tmp/x.db\n", 0o444)
    assert manual_ro.stat().st_mode & 0o200 == 0, "fixture must be non-writable"
    before = _fingerprint(manual_ro)

    proc = _run_guard(home)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "manual=1" in proc.stdout, f"must count the manual profile: {proc.stdout!r}"
    assert "unchecked=0" in proc.stdout, (
        f"the manual profile must not also be counted unchecked: {proc.stdout!r}"
    )
    # the global config IS writable, so the census must show exactly that one write
    assert "changed=1" in proc.stdout, f"only the global config was writable: {proc.stdout!r}"
    assert _fingerprint(manual_ro) == before, "the manual config must be untouched"


@pytestmark_root
def test_guard_warns_on_a_dangling_symlink_config(tmp_path):
    """A dangling-symlink config.yaml is dropped by `[ -f "$f" ] || continue`
    with no WARN at all; it must be surfaced and counted (review round 2)."""
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / "config.yaml").write_text("provider: zai\n")
    d = home / ".hermes" / "profiles" / "sss-dangling"
    d.mkdir(parents=True)
    (d / "config.yaml").symlink_to(d / "gone.yaml")  # target does not exist

    proc = _run_guard(home)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "unchecked=1" in proc.stdout, f"the dangling link must be counted: {proc.stdout!r}"
    assert "dangling" in proc.stdout, f"the dangling link must be surfaced: {proc.stdout!r}"