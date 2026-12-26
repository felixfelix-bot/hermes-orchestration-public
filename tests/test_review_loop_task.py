#!/usr/bin/env python3
"""P1.2: review_loop.build_env threads REVIEW_TASK from the target config."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("review_loop", HERE / "review_loop.py")
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)


def test_build_env_threads_review_task(tmp_path):
    t = {"slug": "x", "github": "o/r", "review_board": "b", "fix_board": "b2",
         "review_task": "spatial_review"}
    env = rl.build_env(t, "detect", state_dir=tmp_path)
    assert env["REVIEW_TASK"] == "spatial_review"


def test_build_env_no_task_when_absent(tmp_path):
    t = {"slug": "x", "github": "o/r", "review_board": "b", "fix_board": "b2"}
    env = rl.build_env(t, "detect", state_dir=tmp_path)
    assert "REVIEW_TASK" not in env
