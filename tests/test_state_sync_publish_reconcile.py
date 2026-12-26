"""Regression tests for the _publish() reconcile-then-commit hazard (t_45e602b5).

``_publish()`` reconciles a diverged checkout before pushing, and
``git_commit()`` commits the *whole* index with a plain ``git commit -m``. If
the checkout is ever left staging a deletion of a path HEAD has that the
worktree never had (a "phantom tombstone" — e.g. an earlier object-DB reconcile
that advanced HEAD without updating the index), the next commit would carry
that deletion to origin and silently delete the remote's work.

These tests reproduce the full cycle in temp repos against a local bare
"origin": two sync ticks straddling a remote-side commit, then assert the
remote-added file survives on the origin after the next commit. The final two
tests pin the push-time invariant directly: ``_publish()`` must refuse to push a
phantom deletion and must allow a staged deletion whose worktree file is live.

Hermetic: everything lives under tmp_path; the global fleet ``core.hooksPath``
is overridden per repo so no real hooks run; no network (origin is a path).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "sync"))

import state_sync as ss  # noqa: E402


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=check)


def _init_repo(path: Path) -> Path:
    """Init a repo with hermetic identity and no inherited hooks.

    ``-c init.templateDir=`` stops the fleet-wide ``init.templateDir`` from
    copying real hooks into ``.git/hooks`` — without it every commit/push in
    the temp repos would run the fleet gitleaks/branch-name hooks.
    """
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-c", "init.templateDir=", "-C", str(path),
                    "init", "-b", "master"], capture_output=True, check=True)
    # Neutralise the fleet-global core.hooksPath so no real hooks run here.
    _git(path, "config", "core.hooksPath", ".git/hooks")
    _git(path, "config", "user.email", "operator@example.com")
    _git(path, "config", "user.name", "t45e602b5 test")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _commit_all(repo: Path, msg: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)


def _origin_has_file(origin: Path, path: str) -> bool:
    r = _git(origin, "cat-file", "-e", f"master:{path}", check=False)
    return r.returncode == 0


def _origin_content(origin: Path, path: str) -> str:
    return _git(origin, "show", f"master:{path}").stdout


class Fleet:
    """A minimal two-node publishing topology: mirror + peer sharing an origin."""

    def __init__(self, tmp_path: Path):
        self.origin = tmp_path / "origin.git"
        subprocess.run(["git", "-c", "init.templateDir=", "init", "-b", "master",
                        "--bare", str(self.origin)],
                       capture_output=True, text=True, check=True)
        self.mirror = _init_repo(tmp_path / "mirror")
        # base commit: one tracked file outside the synced dirs, one inside
        (self.mirror / "docs").mkdir()
        (self.mirror / "docs" / "hand-edited.md").write_text("base\n")
        (self.mirror / "scripts").mkdir()
        (self.mirror / "scripts" / "keep.txt").write_text("base\n")
        _commit_all(self.mirror, "base")
        _git(self.mirror, "remote", "add", "origin", str(self.origin))
        _git(self.mirror, "push", "-u", "origin", "master")
        self.peer = tmp_path / "peer"
        subprocess.run(["git", "-c", "init.templateDir=", "clone",
                        str(self.origin), str(self.peer)],
                       capture_output=True, text=True, check=True)
        _git(self.peer, "config", "user.email", "operator@example.com")
        _git(self.peer, "config", "user.name", "peer test")
        _git(self.peer, "config", "core.hooksPath", ".git/hooks")
        self.live = tmp_path / "live"
        (self.live / "state").mkdir(parents=True)

    def peer_land(self) -> None:
        """Land the peer's commit on origin, rebasing over whatever the mirror
        already pushed (the mirror publishes between peer actions)."""
        _git(self.peer, "pull", "--rebase", "origin", "master")
        _git(self.peer, "push", "origin", "master")

    def sync(self) -> ss.StateSync:
        return ss.StateSync(
            repo_root=self.mirror,
            live_root=self.live,
            mappings=[{"name": "live-state", "kind": "tree",
                       "src": "~/state", "dst": "state/live"}],
            cred_rules=[],
        )


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    return Fleet(tmp_path)


# --------------------------------------------------------------------------- #
# 1. the headline regression: reconcile-then-commit must not delete remote work
# --------------------------------------------------------------------------- #
def test_reconcile_then_commit_does_not_delete_remote_added_file(fleet, capsys):
    # tick 1 — normal sync + push
    (fleet.live / "state" / "one.txt").write_text("v1\n")
    fleet.sync().run_sync(commit=True)
    assert _origin_has_file(fleet.origin, "state/live/one.txt")

    # remote side lands a file the mirror worktree never had
    (fleet.peer / "scripts" / "remote-added.sh").write_text("#!/bin/sh\necho peer\n")
    _commit_all(fleet.peer, "peer adds remote tool")
    fleet.peer_land()

    # tick 2 — local work + diverged reconcile
    (fleet.live / "state" / "two.txt").write_text("v2\n")
    fleet.sync().run_sync(commit=True)

    # the remote-added file must now exist in the mirror checkout...
    assert (fleet.mirror / "scripts" / "remote-added.sh").exists(), (
        "reconcile left the remote-added path missing from the worktree")

    # tick 3 — the next commit cycle: git add + commit the whole index + push
    (fleet.live / "state" / "one.txt").write_text("v1b\n")
    fleet.sync().run_sync(commit=True)

    # ...and must still exist on the origin after that push
    assert _origin_has_file(fleet.origin, "scripts/remote-added.sh"), (
        "next sync tick deleted a file the remote added (t_45e602b5)")
    assert _origin_content(fleet.origin, "scripts/remote-added.sh") == (
        "#!/bin/sh\necho peer\n")
    # the local work of tick 3 survived too
    assert _origin_content(fleet.origin, "state/live/one.txt") == "v1b\n"


def test_reconcile_then_commit_does_not_revert_remote_modified_file(fleet):
    # remote modifies a file the local index holds at the base version
    (fleet.live / "state" / "one.txt").write_text("v1\n")
    fleet.sync().run_sync(commit=True)

    (fleet.peer / "scripts" / "keep.txt").write_text("peer advanced this\n")
    _commit_all(fleet.peer, "peer modifies shared file")
    fleet.peer_land()

    (fleet.live / "state" / "two.txt").write_text("v2\n")
    fleet.sync().run_sync(commit=True)  # diverged reconcile

    (fleet.live / "state" / "one.txt").write_text("v1b\n")
    fleet.sync().run_sync(commit=True)  # the next commit

    assert _origin_content(fleet.origin, "scripts/keep.txt") == "peer advanced this\n"


# --------------------------------------------------------------------------- #
# 2. live dirty work is never clobbered by the catch-up
# --------------------------------------------------------------------------- #
def test_reconcile_never_clobbers_live_dirty_worktree_file(fleet, capsys):
    (fleet.live / "state" / "one.txt").write_text("v1\n")
    fleet.sync().run_sync(commit=True)

    # remote changes a tracked file; the mirror worktree holds a live dirty edit
    (fleet.peer / "docs" / "hand-edited.md").write_text("peer edit\n")
    _commit_all(fleet.peer, "peer edits docs")
    fleet.peer_land()
    dirty = fleet.mirror / "docs" / "hand-edited.md"
    dirty.write_text("LOCAL LIVE EDIT\n")

    (fleet.live / "state" / "two.txt").write_text("v2\n")
    fleet.sync().run_sync(commit=True)  # diverged reconcile happens here

    assert dirty.read_text() == "LOCAL LIVE EDIT\n", (
        "reconcile overwrote a live dirty worktree file")


# --------------------------------------------------------------------------- #
# 3. the push-time invariant: never push a phantom deletion (fail loudly)
# --------------------------------------------------------------------------- #
def test_publish_refuses_to_push_phantom_deletion(fleet):
    (fleet.live / "state" / "one.txt").write_text("v1\n")
    fleet.sync().run_sync(commit=True)

    # Forge the poisoned state the old merge used to leave behind: the index
    # stages a deletion of a HEAD path that the worktree never had.
    _git(fleet.mirror, "rm", "--cached", "scripts/keep.txt")
    (fleet.mirror / "scripts" / "keep.txt").unlink()

    with pytest.raises(RuntimeError, match="refusing to push"):
        fleet.sync()._publish()


def test_publish_allows_staged_deletion_with_live_worktree_file(fleet):
    """A staged deletion whose worktree file still exists is live local work:
    the next ``git add`` stages that content, so it must NOT block the push."""
    (fleet.live / "state" / "one.txt").write_text("v1\n")
    fleet.sync().run_sync(commit=True)

    _git(fleet.mirror, "rm", "--cached", "scripts/keep.txt")  # file stays on disk

    fleet.sync()._publish()  # must not raise
