"""Tests for scripts/fleet/hygiene_scorecard.py (report-only roll-up)."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "scorecard", ROOT / "scripts" / "fleet" / "hygiene_scorecard.py")
scorecard = importlib.util.module_from_spec(spec)
sys.modules["scorecard"] = scorecard
spec.loader.exec_module(scorecard)


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_cron_health_counts_only_enabled_failures(tmp_path):
    jobs = {"jobs": [
        {"id": "a", "name": "A", "enabled": True, "last_status": "error"},
        {"id": "b", "name": "B", "enabled": True, "last_status": "ok"},
        {"id": "c", "name": "C", "enabled": False, "last_status": "error"},
        {"id": "d", "name": "D", "enabled": True,
         "last_status": "delivery_failed", "state": "paused"},
    ]}
    f = tmp_path / "jobs.json"
    f.write_text(json.dumps(jobs))
    h = scorecard.cron_health(f)
    assert h["jobs"] == 4 and h["enabled"] == 3 and h["failing"] == 2
    assert h["failing_names"] == ["A", "D"]
    assert h["enabled_but_paused"] == 1


def test_cron_health_missing_file_is_zero(tmp_path):
    h = scorecard.cron_health(tmp_path / "nope.json")
    assert h["jobs"] == 0 and h["failing"] == 0


def test_branch_health_counts_merged_and_unmerged(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    (repo / "a").write_text("a")
    _git(repo, "add", "a")
    _git(repo, "commit", "-qm", "seed")
    _git(repo, "branch", "merged-one")
    _git(repo, "checkout", "-qb", "unmerged-one")
    (repo / "b").write_text("b")
    _git(repo, "add", "b")
    _git(repo, "commit", "-qm", "more")
    _git(repo, "checkout", "-q", "master")
    _git(repo, "update-ref", "refs/remotes/origin/master", "master")
    h = scorecard.branch_health(repo)
    assert h["local"] == 3
    assert h["merged"] == 2 and h["unmerged"] == 1


def test_drift_health_reads_state(tmp_path):
    st = tmp_path / "state.json"
    st.write_text(json.dumps({"drifted": ["a", "b"], "checked_at": "T"}))
    stamp = tmp_path / "stamp.json"
    stamp.write_text(json.dumps({"sig": "abc", "ts": 1.5}))
    h = scorecard.drift_health(st, stamp)
    assert h["drifted"] == 2 and h["converge_stamp"] == "abc"
    assert h["checked_at"] == "T"


def test_render_includes_every_section():
    sc = {"ts": "T",
          "disk": {"free_gb": 1.0, "used_pct": 50.0},
          "worktrees": {"entries": 2, "max_gb": 20, "orphan_max_age_days": 14},
          "branches": {"local": 3, "merged": 1, "unmerged": 2},
          "drift": {"drifted": 0, "checked_at": "T", "converge_ts": None},
          "cron": {"jobs": 1, "enabled": 1, "failing": 1,
                   "failing_names": ["X"], "enabled_but_paused": 0},
          "timers": {"checked": 1, "not_enabled": ["t.timer"]}}
    out = scorecard.render(sc)
    for needle in ("disk:", "worktrees:", "branches:", "drift:", "cron:",
                   "timers:", "failing jobs: X", "disabled timers: t.timer"):
        assert needle in out


def test_units_and_role_wiring():
    for d in ("systemd", "config/desired/systemd"):
        assert (ROOT / d / "hygiene-scorecard.service").is_file()
        assert (ROOT / d / "hygiene-scorecard.timer").is_file()
    role = (ROOT / "roles/23-state-sync/tasks/main.yml").read_text()
    assert "hygiene-scorecard.timer" in role
