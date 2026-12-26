"""The 2026-10-19 burn: a sync with NOTHING to do must cost ZERO git network calls.

Measured on node-e/nvme: `kanban_git.py sync` reported "synced (6473 changed file(s))"
every 5 minutes for days — a stale pre-fix deployed copy (17,023 B vs master's 31,248 B,
the same deploy-drift class as the Oct-6 heartbeat). Even with the export bug fixed, the
repo's sync() still ran fetch + pull --rebase + push on EVERY cycle, so an idle fleet
burned 288 network round trips/day/node for nothing.

Cold review of the first attempt found three real defects that these tests now pin:
  1. the "every 6th idle run" counter was a module global — the script runs once per
     systemd activation, so it reset to 0 every time and the modulo was UNREACHABLE
     ("periodic fetch" silently meant "never fetch"). State is now a persisted,
     per-repo timestamp.
  2. a plain `fetch` does not apply remote changes to the working tree or the board DB.
     The periodic path must genuinely integrate.
  3. "nothing staged" is NOT "nothing to synchronise": a commit made before a crash or
     failed push leaves a CLEAN tree with the branch AHEAD. Collapsing those two would
     strand unpushed commits forever.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
KG = Path(os.environ.get("KG_PATH", HERE.parent / "scripts" / "fleet" / "kanban_git.py"))


def _load(state_file: Path | None = None):
    if state_file is not None:
        os.environ["KANBAN_REFRESH_STATE"] = str(state_file)
    spec = importlib.util.spec_from_file_location("kg_test", KG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["kg_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _board(boards_root: Path):
    bdir = boards_root / "demo"
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "board.json").write_text('{"name": "Demo"}')
    con = sqlite3.connect(bdir / "kanban.db")
    con.execute("CREATE TABLE IF NOT EXISTS tasks (id TEXT, status TEXT, "
                "assignee TEXT, title TEXT)")
    if not con.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]:
        con.execute("INSERT INTO tasks VALUES ('t_1', 'todo', NULL, 'first')")
    con.commit()
    con.close()


def _repo(tmp_path: Path) -> Path:
    """A realistic clone: bare origin + working repo with upstream tracking.

    The divergence guard refuses to rebase/push a clone with no shared ancestry, so a
    local-only `git init` cannot exercise the sync paths at all.
    """
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "master"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "root"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(origin)],
                   check=True)
    subprocess.run(["git", "-C", str(repo), "push", "-q", "-u", "origin", "master"],
                   check=True)
    return repo


def _spy(monkeypatch, mod):
    calls = []
    real = mod._git

    def spy(repo, *args, timeout=None):
        calls.append(args[0])
        return real(repo, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", spy)
    return calls


def test_an_unchanged_board_costs_no_git_network(monkeypatch, tmp_path):
    mod = _load(tmp_path / "refresh.json")
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)

    calls = _spy(monkeypatch, mod)
    mod.sync(repo, boards)
    mod._mark_refreshed(repo)          # governor not due: this is the pure no-op case
    calls.clear()
    mod.sync(repo, boards)
    net = [c for c in calls if c in ("fetch", "pull", "push")]
    assert net == [], f"an idle sync made network calls: {net}"


def test_refresh_state_is_persisted_across_processes(tmp_path):
    """BUG 1: the counter must survive process exit, or the periodic fetch never fires."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    repo = _repo(tmp_path)
    # a fresh process (module reload) must see the timestamp written by the previous one
    assert mod._refresh_due(repo) is True, "a never-refreshed repo must be due"
    mod._mark_refreshed(repo)
    assert state.exists(), "refresh state was not persisted to disk"
    mod2 = _load(state)                       # simulate the next systemd activation
    assert mod2._refresh_due(repo) is False, (
        "state did not survive the process boundary — 'every 6th run' would be unreachable")


def test_refresh_becomes_due_after_the_interval(monkeypatch, tmp_path):
    state = tmp_path / "refresh.json"
    mod = _load(state)
    repo = _repo(tmp_path)
    mod._mark_refreshed(repo)
    st = json.loads(state.read_text())
    st[str(repo)] = st[str(repo)] - (mod.REFRESH_EVERY_S + 1)
    state.write_text(json.dumps(st))
    assert mod._refresh_due(repo) is True


def test_periodic_refresh_actually_integrates_not_just_fetches(monkeypatch, tmp_path):
    """BUG 2: fetch alone leaves the working tree and board DB stale. It must pull."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    calls = _spy(monkeypatch, mod)
    mod.sync(repo, boards)                    # first run writes + commits
    state.write_text(json.dumps({str(repo): 0}))   # force the governor due
    calls.clear()
    mod.sync(repo, boards)                    # idle, but refresh is due
    assert "fetch" in calls, f"no fetch on the due refresh: {calls}"
    # integration must follow the fetch; push is legitimately absent when idle
    assert any(c in ("pull", "rebase") for c in calls) or "pull" in " ".join(calls), (
        f"refresh fetched but never integrated remote state: {calls}")


def test_unpushed_commits_are_not_stranded_by_the_short_circuit(monkeypatch, tmp_path):
    """BUG 3: clean tree + branch ahead of origin is NOT 'nothing to synchronise'."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    mod.sync(repo, boards)
    # simulate "committed but the push failed": local commit, origin/master left behind
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "unpushed"], check=True)
    assert mod._has_unpushed(repo) is True, "a commit with no upstream must read as unpushed"
    calls = _spy(monkeypatch, mod)
    mod.sync(repo, boards)
    # the unpushed commit must actually be SENT, not merely surveyed
    assert "push" in calls, (
        f"unpushed commit was stranded by the no-op short-circuit: {calls}")


def test_export_does_not_embed_a_volatile_timestamp(tmp_path):
    mod = _load(tmp_path / "refresh.json")
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    mod.export(repo, boards)
    f = repo / "boards" / "demo" / "tasks" / "t_1.json"
    first = json.loads(f.read_text())
    mod.export(repo, boards)
    assert first == json.loads(f.read_text()), "export is not deterministic"
    assert "_exported_at" not in json.loads(f.read_text())

# ── round-2 review findings (2026-10-19) ────────────────────────────────────────

def test_has_unpushed_fails_closed_when_rev_list_errors(monkeypatch, tmp_path):
    """Finding 1: a failed rev-list returned empty stdout -> read as '0 ahead' -> FAIL OPEN.

    A branch tracking a non-origin remote, or any rev-list error, must be treated as
    'cannot prove synchronised', i.e. True.
    """
    mod = _load(tmp_path / "refresh.json")
    repo = _repo(tmp_path)
    real = mod._git

    def broken(repo_, *args, timeout=None):
        if args and args[0] == "rev-list":
            return subprocess.CompletedProcess(args=list(args), returncode=128,
                                               stdout="", stderr="fatal: bad revision")
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", broken)
    assert mod._has_unpushed(repo) is True, "rev-list failure must fail CLOSED"


def test_refresh_state_survives_corrupt_and_wrong_shaped_json(tmp_path):
    """Finding 2: valid JSON of the wrong type ([] or null values) raised and wedged sync."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    repo = _repo(tmp_path)
    for bad in ("[]", '{"x": null}', "not json at all", '{"%s": "abc"}' % repo):
        state.write_text(bad)
        assert mod._refresh_due(repo) is True, f"corrupt state {bad!r} hid a due refresh"
    mod._mark_refreshed(repo)
    assert json.loads(state.read_text()), "state was not repaired after corruption"


def test_mark_refreshed_is_atomic_and_preserves_other_entries(tmp_path):
    """Finding 2: unlocked read-modify-write lost concurrent writers' timestamps."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    repo_a = _repo(tmp_path / "a")
    repo_b = _repo(tmp_path / "b")
    mod._mark_refreshed(repo_a)
    mod._mark_refreshed(repo_b)          # must not drop repo_a
    st = json.loads(state.read_text())
    assert str(repo_a) in st and str(repo_b) in st, f"lost a concurrent entry: {st}"


def test_failed_fetch_does_not_suppress_the_retry(monkeypatch, tmp_path):
    """Finding 3: marking refreshed after a FAILED fetch suppressed the retry for 2h."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    mod.sync(repo, boards)               # first run commits
    state.write_text(json.dumps({str(repo): 0}))     # force the refresh due
    real = mod._git

    def bad_fetch(repo_, *args, timeout=None):
        if args and args[0] == "fetch":
            return subprocess.CompletedProcess(args=list(args), returncode=1,
                                               stdout="", stderr="network down")
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", bad_fetch)
    mod.sync(repo, boards)
    assert mod._refresh_due(repo) is True, (
        "a failed fetch recorded success — the retry would be suppressed for a full interval")


def test_conflicted_rebase_is_aborted_not_left_in_place(monkeypatch, tmp_path):
    """Finding 3: a pull that starts a rebase and conflicts must not block later syncs."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    mod.sync(repo, boards)
    state.write_text(json.dumps({str(repo): 0}))
    real = mod._git

    def conflicted(repo_, *args, timeout=None):
        if args and args[0] == "pull":
            # simulate git leaving a half-finished rebase behind
            (repo_ / ".git" / "rebase-merge").mkdir(exist_ok=True)
            return subprocess.CompletedProcess(args=list(args), returncode=1,
                                               stdout="", stderr="CONFLICT")
        if args and args[0] == "rebase":
            # model git: --abort really cleans up the in-progress rebase
            import shutil
            shutil.rmtree(repo_ / ".git" / "rebase-merge", ignore_errors=True)
            return subprocess.CompletedProcess(args=list(args), returncode=0,
                                               stdout="", stderr="")
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", conflicted)
    mod.sync(repo, boards)
    assert not (repo / ".git" / "rebase-merge").exists(), (
        "a conflicted rebase was left in place, blocking every subsequent sync")
    assert mod._refresh_due(repo) is True, "a conflicted pull must not record success"


# ── round-3 review findings ─────────────────────────────────────────────────────

def test_non_finite_and_future_timestamps_cannot_suppress_refresh(tmp_path):
    """Finding 1: float('nan')/float('inf') parse fine but compare False forever."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    repo = _repo(tmp_path)
    for bad in ('{"%s": NaN}', '{"%s": Infinity}', '{"%s": -Infinity}',
                '{"%s": 1e309}', '{"%s": "nan"}'):
        state.write_text(bad % repo)
        assert mod._refresh_due(repo) is True, f"{bad} suppressed refresh permanently"
    # a timestamp far in the FUTURE must also be due (clock step, corrupt value)
    state.write_text(json.dumps({str(repo): time.time() + 10**7}))
    assert mod._refresh_due(repo) is True, "a future timestamp hid drift"


def test_interrupted_rebase_is_recovered_before_any_work(monkeypatch, tmp_path):
    """Finding 4: a SIGKILL mid-rebase left state that the next sync worked on top of."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    (repo / ".git" / "rebase-merge").mkdir()
    real = mod._git
    seen = []

    def spy(repo_, *args, timeout=None):
        seen.append(args[0])
        if args and args[0] == "rebase":
            import shutil
            shutil.rmtree(repo_ / ".git" / "rebase-merge", ignore_errors=True)
            return subprocess.CompletedProcess(args=list(args), returncode=0,
                                               stdout="", stderr="")
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", spy)
    mod.sync(repo, boards)
    assert not (repo / ".git" / "rebase-merge").exists(), "leftover rebase survived a sync"
    # recovery must happen BEFORE the index/working tree is touched
    assert seen.index("rebase") < seen.index("add"), (
        f"index touched before interrupted state was recovered: {seen[:6]}")


def test_failed_autostash_recovery_stops_before_any_staging(monkeypatch, tmp_path):
    """Finding (round 4): an ignored `stash pop` failure let `git add -A` stage CONFLICT
    MARKERS as resolved, and the normal commit/push path would then publish corrupt boards."""
    state = tmp_path / "refresh.json"
    mod = _load(state)
    boards = tmp_path / "boards"
    _board(boards)
    repo = _repo(tmp_path)
    (repo / ".git" / "rebase-merge").mkdir()
    real = mod._git
    seen = []

    def conflicted_pop(repo_, *args, timeout=None):
        seen.append(args[0])
        if args and args[0] == "rebase":
            import shutil
            shutil.rmtree(repo_ / ".git" / "rebase-merge", ignore_errors=True)
            return subprocess.CompletedProcess(args=list(args), returncode=0,
                                               stdout="", stderr="")
        if args and args[0] == "stash" and len(args) > 1 and args[1] == "list":
            return subprocess.CompletedProcess(args=list(args), returncode=0,
                                               stdout="stash@{0} autostash\n", stderr="")
        if args and args[0] == "stash" and len(args) > 1 and args[1] == "pop":
            return subprocess.CompletedProcess(args=list(args), returncode=1,
                                               stdout="", stderr="CONFLICT (content)")
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", conflicted_pop)
    with __import__("pytest").raises(SystemExit):
        mod.sync(repo, boards)
    # the whole point: no export, no staging, no commit, no push after a failed recovery
    for forbidden in ("add", "commit", "push"):
        assert forbidden not in seen, f"{forbidden} ran after failed autostash recovery: {seen}"


def test_autostash_pop_targets_the_actual_stash_entry(monkeypatch, tmp_path):
    """Popping stash@{0} blindly is wrong when the autostash is not the newest entry."""
    mod = _load(tmp_path / "refresh.json")
    repo = _repo(tmp_path)
    (repo / ".git" / "rebase-merge").mkdir()
    real = mod._git
    popped = []

    def spy(repo_, *args, timeout=None):
        if args and args[0] == "rebase":
            import shutil
            shutil.rmtree(repo_ / ".git" / "rebase-merge", ignore_errors=True)
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")
        if args and args[0] == "stash" and len(args) > 1 and args[1] == "list":
            return subprocess.CompletedProcess(
                args=list(args), returncode=0,
                stdout="stash@{0} WIP unrelated\nstash@{1} autostash\n", stderr="")
        if args and args[0] == "stash" and len(args) > 1 and args[1] == "pop":
            popped.append(list(args))
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")
        return real(repo_, *args, timeout=timeout)

    monkeypatch.setattr(mod, "_git", spy)
    mod._recover_interrupted(repo)
    assert popped and "stash@{1}" in popped[0], (
        f"popped the wrong stash entry: {popped}")
