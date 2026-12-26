"""Tests for apply_board_repos (config-as-code board->repo application)."""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "apply_board_repos.py"


def _run(env_home: Path, mapping: dict, dry=False):
    mp = env_home / "map.json"
    mp.write_text(json.dumps(mapping))
    cmd = [sys.executable, str(SCRIPT), "--map", str(mp)]
    if dry:
        cmd.append("--dry-run")
    return subprocess.run(cmd, capture_output=True, text=True,
                          env={"HERMES_HOME": str(env_home), "PATH": "/usr/bin:/bin"})


def test_applies_only_missing_or_changed(tmp_path):
    boards = tmp_path / "kanban" / "boards"
    (boards / "plebeian-pr-reviews").mkdir(parents=True)
    (boards / "market").mkdir(parents=True)
    (boards / "plebeian-pr-reviews" / "board.json").write_text(
        json.dumps({"slug": "plebeian-pr-reviews"}))
    (boards / "market" / "board.json").write_text(
        json.dumps({"slug": "market", "repo": "market"}))
    r = _run(tmp_path, {"plebeian-pr-reviews": "market", "market": "market"})
    assert r.returncode == 0, r.stderr
    assert "applied=1" in r.stdout, r.stdout  # market already correct
    cfg = json.loads((boards / "plebeian-pr-reviews" / "board.json").read_text())
    assert cfg["repo"] == "market"


def test_dry_run_writes_nothing(tmp_path):
    boards = tmp_path / "kanban" / "boards"
    (boards / "wingmen").mkdir(parents=True)
    (boards / "wingmen" / "board.json").write_text(json.dumps({"slug": "wingmen"}))
    r = _run(tmp_path, {"wingmen": "wingmen-ops"}, dry=True)
    assert r.returncode == 0, r.stderr
    cfg = json.loads((boards / "wingmen" / "board.json").read_text())
    assert "repo" not in cfg


def test_missing_board_is_counted_not_fatal(tmp_path):
    (tmp_path / "kanban" / "boards").mkdir(parents=True)
    r = _run(tmp_path, {"ghost": "market"})
    assert r.returncode == 0, r.stderr
    assert "missing_boards=1" in r.stdout, r.stdout


if __name__ == "__main__":
    import tempfile
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            with tempfile.TemporaryDirectory() as t:
                fn(Path(t))
            print("PASS", name)
