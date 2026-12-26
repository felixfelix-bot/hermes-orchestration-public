"""Tests for review-lane dispatch repo resolution (fleet_scheduler._repo_for_board).

Regression: a work-lane board that is not itself a repo (plebeian-pr-reviews)
produced tasks tagged ``repo:<board>``, which no node's fit profile contains, so
every node skipped them (``unfit: missing repo:<board>``) and the cards stranded
in ``ready`` forever with no review ever published on the PR.

Hermetic: every case runs against a temp boards root.
"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fleet_queue as fq  # noqa: E402
import fleet_scheduler as fs  # noqa: E402


def _mkboard(root: Path, slug: str, **cfg) -> Path:
    d = root / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "board.json").write_text(json.dumps({"slug": slug, **cfg}))
    return d


def test_explicit_repo_field_wins():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        _mkboard(root, "plebeian-pr-reviews", repo="market")
        _mkboard(root, "plebeian-my-prs", repo="market")
        _mkboard(root, "plebeian", repo="market")
        assert fs._repo_for_board("plebeian-pr-reviews", root) == "market"
        assert fs._repo_for_board("plebeian-my-prs", root) == "market"
        assert fs._repo_for_board("plebeian", root) == "market"


def test_default_workdir_basename_is_used():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        _mkboard(root, "nostrhackday",
                 default_workdir="/home/x/repos/nostrhackday-site")
        assert fs._repo_for_board("nostrhackday", root) == "nostrhackday-site"


def test_local_only_board_requires_no_repo():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        _mkboard(root, "admin", local_only=True)
        assert fs._repo_for_board("admin", root) == ""


def test_repo_named_board_is_unchanged():
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        _mkboard(root, "market")
        _mkboard(root, "balloon-fresh")
        assert fs._repo_for_board("market", root) == "market"
        assert fs._repo_for_board("balloon-fresh", root) == "balloon-fresh"
        assert fs._repo_for_board("fleet", root) == ""


def test_lane_board_task_is_now_routable_not_skipped():
    repo = "market"
    task = fq.classify("plebeian-pr-reviews", repo,
                       "Review PR #1318: fix(auctions)", "")
    assert task["requires"] == ["repo:market"], task["requires"]
    fit = {"repos": ["market"], "capabilities": [], "exclusions": [],
           "max_class": "heavy"}
    decision, why = fq.route(task, {"headroom_score": 9.0}, [], fit, 0.0)
    assert not (decision == "skip" and "unfit" in why), (decision, why)


def test_worker_assignee_wins_over_heuristics():
    prof = fs._profile_for({"title": "Review PR #1318: fix(auctions)",
                            "body": "", "assignee": "worker-reviewer-kimi"})
    assert prof == "worker-reviewer-kimi", prof


def test_non_worker_assignee_is_ignored():
    prof = fs._profile_for({"title": "Review PR #1318: fix(auctions)",
                            "body": "", "assignee": "manager"})
    assert prof != "manager", prof
    assert prof.startswith("worker-"), prof


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
