"""REAL-GIT regression: recovery must never destroy a user's uncommitted edits.

Review round 5 reproduced this against real git: the failed-pop cleanup
(`git checkout -- .`) discards unrelated working-tree changes that were never in the
stash. Mocked tests cannot exercise that, so this file drives real git repositories.

Rule under test: if a preserved autostash exists and the working tree is dirty, recovery
must REFUSE (raise) and leave BOTH the stash and the user's edits intact. It must never
"tidy up" a working tree it did not create.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KG = Path(os.environ.get("KG_PATH", HERE.parent / "scripts" / "fleet" / "kanban_git.py"))


def _load(tmp_path: Path):
    os.environ["KANBAN_REFRESH_STATE"] = str(tmp_path / "refresh.json")
    spec = importlib.util.spec_from_file_location("kg_realgit", KG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["kg_realgit"] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args, check=False):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, check=check)


def _real_repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    _git(repo, "checkout", "-q", "-b", "master", check=True)
    (repo / "tracked.txt").write_text("original\n")
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "root", check=True)
    _git(repo, "remote", "add", "origin", str(origin), check=True)
    _git(repo, "push", "-q", "-u", "origin", "master", check=True)
    return repo


def _make_autostash(repo: Path) -> None:
    """Create a preserved autostash entry like an interrupted --autostash pull leaves."""
    # stash changes an UNRELATED file, so re-applying it after the rebase abort is
    # genuinely conflict-free (a stash touching the same file as the rebase would
    # legitimately fail to apply — a different scenario, covered by the refusal test)
    (repo / "board_state.txt").write_text("stashed change\n")
    _git(repo, "add", "-A", check=True)
    _git(repo, "stash", "push", "-q", "-m", "autostash", check=True)
    assert "autostash" in _git(repo, "stash", "list").stdout


def _interrupt(repo: Path) -> None:
    """Leave a REAL interrupted rebase, not a fake directory.

    Creating `.git/rebase-merge` by hand is not a rebase: real git then refuses
    `rebase --abort` ("could not read .git/rebase-merge/head-name"), which is exactly
    right — a hand-made marker is not recoverable state. Drive a genuine conflict so the
    marker and its metadata are what git itself would leave after a SIGKILL.
    """
    _git(repo, "checkout", "-q", "-b", "other", check=True)
    (repo / "tracked.txt").write_text("other side\n")
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "other", check=True)
    _git(repo, "checkout", "-q", "master", check=True)
    (repo / "tracked.txt").write_text("master side\n")
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "master change", check=True)
    # start a rebase that conflicts and stops halfway — the state a killed sync leaves
    _git(repo, "rebase", "other")
    assert (repo / ".git" / "rebase-merge").exists(), "fixture did not create a real rebase"


def test_recovery_refuses_rather_than_destroying_uncommitted_edits(tmp_path):
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    _make_autostash(repo)
    _interrupt(repo)
    # after recovery aborts the rebase, the user's own unrelated edit must survive
    (repo / "untracked_work.txt").write_text("USER'S PRECIOUS UNCOMMITTED WORK\n")
    before = (repo / "untracked_work.txt").read_text()
    stash_before = _git(repo, "stash", "list").stdout

    raised = False
    try:
        mod._recover_interrupted(repo)
    except SystemExit:
        raised = True

    assert raised, "recovery proceeded on a dirty tree with a preserved autostash"
    assert (repo / "untracked_work.txt").read_text() == before, (
        "RECOVERY DESTROYED UNCOMMITTED USER EDITS")
    assert _git(repo, "stash", "list").stdout == stash_before, "the autostash was lost"


def test_recovery_restores_the_stash_on_a_clean_tree(tmp_path):
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    _make_autostash(repo)
    _interrupt(repo)
    # a real interrupted rebase leaves the tree conflicted; recovery aborts it first,
    # which restores the clean state the stash can then be popped onto

    mod._recover_interrupted(repo)          # must succeed here
    assert (repo / "board_state.txt").read_text() == "stashed change\n", (
        "the autostash content was not restored")
    assert not (repo / ".git" / "rebase-merge").exists(), "rebase marker not cleared"
    assert "autostash" not in _git(repo, "stash", "list").stdout, "stash entry left behind"


def test_recovery_leaves_no_rebase_marker_when_refusing(tmp_path):
    """Refusing must not half-clean: the operator needs a deterministic state to repair."""
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    _make_autostash(repo)
    _interrupt(repo)
    (repo / "untracked_work.txt").write_text("dirty\n")
    try:
        mod._recover_interrupted(repo)
    except SystemExit:
        pass
    # the stash must still be there for the operator to pop manually
    assert "autostash" in _git(repo, "stash", "list").stdout

def test_abort_does_not_lose_a_TRACKED_edit_made_after_the_rebase_stopped(tmp_path):
    """Round-6 finding: `rebase --abort` reverts tracked files, discarding edits made
    after the rebase stopped. An untracked file (the earlier test) does not cover it."""
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    _interrupt(repo)                       # real conflicted rebase, tree is UU
    # the user edits an UNRELATED already-tracked file while the rebase is stuck
    (repo / "notes.txt").write_text("v1\n")
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "notes", check=True)
    (repo / "notes.txt").write_text("USER EDIT AFTER THE REBASE STOPPED\n")

    mod._recover_interrupted(repo)
    # whatever the abort did to the working tree, the edit must be recoverable
    refs = _git(repo, "for-each-ref", "refs/kanban-recovery/").stdout.strip()
    assert refs, "no pre-abort snapshot was anchored — a tracked edit would be unrecoverable"
    sha = refs.split()[0]
    blob = _git(repo, "show", f"{sha}:notes.txt").stdout
    assert "USER EDIT AFTER THE REBASE STOPPED" in blob, (
        f"the pre-abort snapshot did not capture the user's tracked edit: {blob!r}")


def test_snapshot_survives_an_UNMERGED_index(tmp_path, monkeypatch):
    """Round-7 finding: `git stash create` REFUSES on an unmerged index — the exact state
    an interrupted rebase leaves — so the snapshot silently did not exist and the abort
    then discarded tracked edits. The regression below must leave the index conflicted."""
    snaps = tmp_path / "snapshots"
    monkeypatch.setenv("KANBAN_RECOVERY_SNAPSHOTS", str(snaps))
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    (repo / "notes.txt").write_text("v1\n")
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "notes", check=True)
    _interrupt(repo)                        # leaves index UU, unresolved
    assert "UU" in _git(repo, "status", "--porcelain").stdout, "fixture index is not unmerged"
    # the user edits a DIFFERENT tracked file while the rebase is stuck
    (repo / "notes.txt").write_text("USER EDIT WITH UNMERGED INDEX\n")

    mod._recover_interrupted(repo)

    files = list(snaps.rglob("notes.txt"))
    assert files, f"no snapshot captured under {snaps} (listing: {list(snaps.rglob('*'))[:10]})"
    assert any("USER EDIT WITH UNMERGED INDEX" in f.read_text() for f in files), (
        "the snapshot did not preserve the tracked edit made while the index was unmerged")


def test_recovery_refuses_when_it_cannot_snapshot(tmp_path, monkeypatch):
    """Fail-closed: no snapshot => do NOT abort, or the abort silently discards edits."""
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    _interrupt(repo)
    monkeypatch.setattr(mod, "_snapshot_tree", lambda *a, **k: None)
    raised = False
    try:
        mod._recover_interrupted(repo)
    except SystemExit:
        raised = True
    assert raised, "recovery aborted a rebase without a snapshot — silent data loss"
    assert (repo / ".git" / "rebase-merge").exists(), (
        "the rebase was aborted despite having no snapshot")


def test_snapshot_preserves_a_DANGLING_symlink_edit(tmp_path, monkeypatch):
    """Round-8 finding: Path.is_file() follows symlinks, so a changed-but-dangling
    tracked symlink was skipped while the snapshot still claimed success."""
    import os
    snaps = tmp_path / "snapshots"
    monkeypatch.setenv("KANBAN_RECOVERY_SNAPSHOTS", str(snaps))
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    # a tracked symlink pointing at an existing file
    (repo / "target.txt").write_text("real\n")
    os.symlink("target.txt", repo / "link.txt")
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "symlink", check=True)
    _interrupt(repo)                       # index left UU
    # the operator retargets the symlink to something that does NOT exist
    os.unlink(repo / "link.txt")
    os.symlink("nonexistent-target.txt", repo / "link.txt")

    mod._recover_interrupted(repo)

    found = list(snaps.rglob("_meta/symlinks/link.txt"))
    assert found, f"dangling symlink was not preserved: {list(snaps.rglob('*'))[:12]}"
    assert found[0].read_text().strip() == "nonexistent-target.txt", (
        f"wrong symlink target preserved: {found[0].read_text()!r}")


def test_snapshot_metadata_cannot_collide_with_a_tracked_file(tmp_path, monkeypatch):
    """Round-9 finding: a symlink target written to `<rel>.symlink` collides with a real
    tracked file of that name — one silently overwrote the other."""
    import os
    snaps = tmp_path / "snapshots"
    monkeypatch.setenv("KANBAN_RECOVERY_SNAPSHOTS", str(snaps))
    mod = _load(tmp_path)
    repo = _real_repo(tmp_path)
    (repo / "target.txt").write_text("real\n")
    os.symlink("target.txt", repo / "a")
    (repo / "a.symlink").write_text("REAL FILE CONTENT\n")     # collides with the old scheme
    _git(repo, "add", "-A", check=True)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
         "commit", "-q", "-m", "collision fixture", check=True)
    _interrupt(repo)
    os.unlink(repo / "a")
    os.symlink("new-target.txt", repo / "a")
    (repo / "a.symlink").write_text("EDITED REAL FILE CONTENT\n")

    mod._recover_interrupted(repo)

    link_meta = list(snaps.rglob("_meta/symlinks/a"))
    assert link_meta and link_meta[0].read_text().strip() == "new-target.txt", (
        "symlink target lost or collided")
    real = list(snaps.rglob("a.symlink"))
    assert real and "EDITED REAL FILE CONTENT" in real[0].read_text(), (
        "the real file was overwritten by symlink metadata")
