"""worktree-reaper.sh must exit 0 when it COMPLETES its job.

Regression (2026-10-10, cron 98239857aa0e 'worktree-reaper', no_agent,
deliver=local): the script exited 1 on EVERY successful run. Its final statement
was

    [ "${n:-0}" -gt 0 ] && echo "..."

inside node_modules_guard(), which is the LAST call in the per-repo loop. A
false `[ ... ]` test yields status 1, so any repo with no committed
node_modules made the whole script exit 1.

Consequence: the scheduler records `failed`. This is a no_agent cron, so a
non-zero exit is an error alert; and cron-failure-breaker pauses a job after 2
consecutive failures — silently stopping worktree reaping, which is exactly the
accumulation this script exists to prevent.

Live evidence 2026-10-10 04:38:

    worktree-reaper: .../hermes-orchestration base=master pruned=2 skipped=5 \\
                     outstanding=30                     <- successful
    REAPER_RC=1                                             <- recorded as failed

Contract asserted here: a completed run exits 0 (findings go to stdout); only a
genuine crash of the script itself may exit non-zero.
"""
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "fleet" / "worktree-reaper.sh"


def _run(*args):
    return subprocess.run(
        ["bash", str(SCRIPT), "--dry-run", *args],
        capture_output=True,
        text=True,
        timeout=120,
    )


def _git_init(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "."], cwd=path, check=True, timeout=60)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "--allow-empty", "-m", "init"],
        cwd=path, check=True, timeout=60,
    )


def test_clean_repo_without_node_modules_exits_zero(tmp_path):
    """THE live failure: no committed node_modules => must still exit 0."""
    repo = tmp_path / "clean"
    _git_init(repo)
    p = _run("--repo", str(repo))
    assert p.returncode == 0, (
        f"a completed run must exit 0 (got {p.returncode}); stdout={p.stdout!r}"
    )


def test_repo_with_tracked_node_modules_exits_zero_and_reports(tmp_path):
    """The other branch: the finding is still reported, and still exits 0."""
    repo = tmp_path / "nodemods"
    _git_init(repo)
    (repo / "node_modules" / "dep").mkdir(parents=True)
    (repo / "node_modules" / "dep" / "index.js").write_text("x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, timeout=60)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-q", "-m", "add node_modules"],
        cwd=repo, check=True, timeout=60,
    )
    p = _run("--repo", str(repo))
    assert p.returncode == 0, f"must exit 0 (got {p.returncode})"
    assert "node-modules-tracked" in p.stdout, "the finding must still be reported"


def test_multiple_repos_exit_zero(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    _git_init(a)
    _git_init(b)
    p = _run("--repo", str(a), "--repo", str(b))
    assert p.returncode == 0, f"must exit 0 (got {p.returncode})"


def test_script_is_intact():
    """The regression was a bare `[ ... ] && echo` as the final statement."""
    body = SCRIPT.read_text()
    assert not [
        ln for ln in body.splitlines()
        if ln.strip().startswith("[ ") and ln.rstrip().endswith("&& echo")
    ], "a bare `[ ... ] && echo` leaks exit status 1 — wrap it in an if/fi"
