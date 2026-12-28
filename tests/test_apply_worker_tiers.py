#!/usr/bin/env python3
"""Tests for scripts/fleet/apply_worker_tiers.py (A3)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import apply_worker_tiers as awt  # noqa: E402

CFG = """model:
  default: glm-5.2
  provider: zai
agent:
  default: keep-me
"""


def test_set_model_default_only_touches_model_block():
    new, changed = awt.set_model_default(CFG, "tier/coding-worker")
    assert changed
    assert "  default: tier/coding-worker" in new
    assert "  default: keep-me" in new          # agent.default untouched
    assert "default: glm-5.2" not in new


def test_set_model_default_is_idempotent():
    new, changed = awt.set_model_default(CFG, "glm-5.2")
    assert not changed and new == CFG


def test_target_for_exclude_override_default():
    m = {"default": "tier/coding-worker",
         "exclude_globs": ["worker-reviewer-*"],
         "overrides": {"worker-heavy": "tier/worker-heavy"}}
    assert awt.target_for("worker-reviewer-glm", m) is None
    assert awt.target_for("worker-heavy", m) == "tier/worker-heavy"
    assert awt.target_for("worker-art", m) == "tier/coding-worker"


def test_plan_and_apply(tmp_path, capsys):
    prof = tmp_path / "profiles"
    for name, model in [("worker-art", "glm-5.2"), ("worker-heavy", "glm-5.3"),
                        ("worker-reviewer-glm", "tier/review-glm")]:
        d = prof / name
        d.mkdir(parents=True)
        (d / "config.yaml").write_text(f"model:\n  default: {model}\n")
    m = {"default": "tier/coding-worker",
         "exclude_globs": ["worker-reviewer-*"],
         "overrides": {"worker-heavy": "tier/worker-heavy"}}
    rows = dict((n, (c, t)) for n, c, t in awt.plan(m, prof))
    assert "worker-reviewer-glm" not in rows          # excluded
    assert rows["worker-art"] == ("glm-5.2", "tier/coding-worker")
    assert rows["worker-heavy"] == ("glm-5.3", "tier/worker-heavy")

    mp = tmp_path / "map.json"
    mp.write_text(json.dumps(m))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check"]) == 1
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--apply"]) == 0
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check"]) == 0
