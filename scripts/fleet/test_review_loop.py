#!/usr/bin/env python3
"""Unit tests for the config-driven review loop (pure functions). Run:
  python3 -m pytest scripts/fleet/test_review_loop.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load():
    spec = importlib.util.spec_from_file_location("review_loop", HERE / "review_loop.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rl = _load()


def test_load_targets_merges_defaults(tmp_path):
    p = tmp_path / "rt.json"
    p.write_text(json.dumps({
        "defaults": {"review_class": "simple", "own_authors": ["me"]},
        "targets": {"r1": {"github": "o/r1", "review_board": "b1", "fix_board": "b1",
                           "review_class": "risky"}},
    }))
    t = rl.load_targets(p)
    assert t["r1"]["github"] == "o/r1"
    assert t["r1"]["review_class"] == "risky"     # override wins
    assert t["r1"]["own_authors"] == ["me"]        # default inherited
    assert t["r1"]["slug"] == "r1"


def test_build_env_detect(tmp_path):
    t = {"slug": "r1", "github": "o/r1", "review_board": "b1", "fix_board": "b1",
         "own_authors": ["a", "b"], "reviewer_assignee": "worker-reviewer-kimi",
         "gate2_assignee": "worker-reviewer-glm", "publish": "comment"}
    env = rl.build_env(t, "detect", state_dir=tmp_path, base_env={})
    assert env["REVIEW_REPO"] == "o/r1"
    assert env["REVIEW_BOARD"] == "b1"
    assert env["REVIEW_OWN_AUTHORS"] == "a,b"
    assert env["PLEBEIAN_GATE_STATE"].endswith("review-r1-gate-state.json")
    assert "HERMES_DELEGATED_CHILD_CONTEXT" not in env


def test_build_env_enqueue(tmp_path):
    t = {"slug": "r1", "github": "o/r1", "review_board": "b1", "fix_board": "f1",
         "own_authors": ["a"], "fix_assignee": "worker-pr-fixer"}
    env = rl.build_env(t, "enqueue", state_dir=tmp_path,
                       base_env={"HERMES_DELEGATED_CHILD_CONTEXT": "1"})
    assert env["REVIEW_FIX_BOARD"] == "f1"
    assert env["REVIEW_FIX_ASSIGNEE"] == "worker-pr-fixer"
    assert env["REVIEW_COVER_BOARDS"] == "f1,b1"
    assert env["PLEBEIAN_REVIEW_ENQUEUE_STATE"].endswith("review-r1-enqueue-state.json")
    assert "HERMES_DELEGATED_CHILD_CONTEXT" not in env


def test_build_env_bad_mode():
    try:
        rl.build_env({"slug": "x"}, "bogus")
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_repo_registry_ships_four_targets():
    reg = Path(__file__).resolve().parent.parent.parent / "state" / "fleet" / "review_targets.json"
    t = rl.load_targets(reg)
    assert {"tollgate-module-basic-go", "tollgate-captive-portal-site",
            "tollgate-installer", "ftf-packages"} <= set(t)


def test_detect_defaults_to_auto_reviewer_choice(tmp_path):
    """Operator policy 2026-09-22: no hardcoded reviewer family in the loop.

    The detector CREATOR chooses (glm first, author family excluded, kimi last),
    so the loop must hand it `auto` and let it decide. A target may still PIN a
    family explicitly — that path is covered by test_build_env_detect.
    """
    t = {"slug": "r1", "github": "o/r1", "review_board": "b1", "fix_board": "b1",
         "own_authors": ["a"]}
    env = rl.build_env(t, "detect", state_dir=tmp_path, base_env={})
    assert env["REVIEW_ASSIGNEE"] == "auto", "the loop must not hardcode kimi"
    assert env["REVIEW_GATE2_ASSIGNEE"] == "auto", "gate 2 is chosen too, not pinned"


def test_shipped_registry_does_not_pin_a_reviewer_family():
    """The deployed registry defaults must be `auto` (the chooser decides)."""
    reg = Path(__file__).resolve().parent.parent.parent / "state" / "fleet" / "review_targets.json"
    defaults = json.loads(reg.read_text())["defaults"]
    assert defaults["reviewer_assignee"] == "auto", defaults["reviewer_assignee"]
    assert defaults["gate2_assignee"] == "auto", defaults["gate2_assignee"]


if __name__ == "__main__":
    import tempfile, traceback
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(Path(tempfile.mkdtemp()))
                print(f"ok   {name}")
            except Exception:  # noqa: BLE001
                fails += 1
                print(f"FAIL {name}"); traceback.print_exc()
    raise SystemExit(1 if fails else 0)
