#!/usr/bin/env python3
"""Unit tests for apply_worker_caps (config-as-code tiered iteration floor).

Run:
  python3 scripts/fleet/test_apply_worker_caps.py
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


awc = _load("apply_worker_caps")

CFG = """model:
  default: tier/coding-worker
agent:
  max_turns: 60
  verbose: false
toolsets:
  - hermes-cli
"""


def test_replace_existing():
    new, changed = awc.set_agent_max_turns(CFG, 120)
    assert changed
    assert "  max_turns: 120\n" in new
    assert "max_turns: 60" not in new


def test_noop_when_equal():
    new, changed = awc.set_agent_max_turns(CFG, 60)
    assert not changed and new == CFG


def test_insert_when_missing():
    text = "model:\n  default: x\nagent:\n  verbose: false\n"
    new, changed = awc.set_agent_max_turns(text, 120)
    assert changed
    assert "  max_turns: 120\n" in new
    assert new.index("max_turns") < new.index("verbose")


def test_append_when_no_agent_block():
    text = "model:\n  default: x\n"
    new, changed = awc.set_agent_max_turns(text, 120)
    assert changed
    assert new.endswith("agent:\n  max_turns: 120\n")
    assert awc.read_agent_max_turns(new) == "120"


def test_read_agent_max_turns():
    assert awc.read_agent_max_turns(CFG) == "60"
    assert awc.read_agent_max_turns("model:\n  default: x\n") is None


def test_read_model_default():
    assert awc.read_model_default(CFG) == "tier/coding-worker"
    assert awc.read_model_default("agent:\n  max_turns: 10\n") is None


def test_target_for_tier_floors_override_exclude():
    m = {"min_max_turns": 120,
         "tier_floors": {"tier/coding-worker": 160, "tier/worker-heavy": 160,
                         "tier/manager-min": 60},
         "exclude_globs": ["worker-reviewer-*", "worker-pr-reviewer"],
         "overrides": {"manager": 60}}
    # coding tier raises the floor to 160
    assert awc.target_for("worker-a", m, "120", "tier/coding-worker") == 160
    assert awc.target_for("worker-a", m, "200", "tier/coding-worker") == 200
    # light/default tier keeps 120
    assert awc.target_for("worker-doc", m, "60", "tier/docs") == 120
    assert awc.target_for("worker-doc", m, "?", "tier/docs") == 120
    # manager override wins (60), even though it has no tier
    assert awc.target_for("manager", m, "20", None) == 60
    assert awc.target_for("manager", m, "120", None) == 60
    # reviewers excluded
    assert awc.target_for("worker-reviewer-glm", m, "40", "tier/review-glm") is None
    assert awc.target_for("worker-pr-reviewer", m, "40", None) is None


def _mk(tmp: Path, name: str, mt: int | None, tier: str | None = "tier/coding-worker"):
    d = tmp / name
    d.mkdir(parents=True)
    body = "model:\n"
    if tier:
        body += f"  default: {tier}\n"
    body += "agent:\n"
    body += f"  max_turns: {mt}\n" if mt is not None else "  verbose: false\n"
    (d / "config.yaml").write_text(body)


def test_managed_globs_include_manager_and_exclude_reviewers(tmp_path=None):
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mk(tmp, "worker-base", 160)
        _mk(tmp, "worker-admin", 120)
        _mk(tmp, "worker-reviewer-glm", 40, tier="tier/review-glm")
        _mk(tmp, "manager", 20, tier=None)
        m = json.loads((HERE.parents[1] / "state" / "fleet" / "worker_caps.json").read_text())
        mgr = {p.parent.name for p in awc.managed_profiles(tmp, m)}
        assert {"worker-base", "worker-admin", "manager"} <= mgr
        # exclude_globs is applied by plan(), not the glob
        rows = {n for n, _, _ in awc.plan(m, tmp)}
        assert "worker-reviewer-glm" not in rows
        assert {"worker-base", "worker-admin", "manager"} <= rows


def test_plan_and_apply_and_check(tmp_path=None):
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        _mk(tmp, "worker-base", 160)
        _mk(tmp, "worker-admin", 60)
        _mk(tmp, "worker-reviewer-glm", 40, tier="tier/review-glm")
        _mk(tmp, "manager", 20, tier=None)
        mapping = {"min_max_turns": 120,
                   "tier_floors": {"tier/coding-worker": 160, "tier/manager-min": 60},
                   "managed_globs": ["worker-*", "manager"],
                   "exclude_globs": ["worker-reviewer-*"],
                   "overrides": {"manager": 60}}
        rows = awc.plan(mapping, tmp)
        names = {n for n, _, _ in rows}
        assert "worker-reviewer-glm" not in names
        drift = [(n, c, t) for n, c, t in rows if str(c) != str(t)]
        assert ("worker-admin", "60", 160) in drift   # coding tier -> 160
        assert ("manager", "20", 60) in drift
        assert ("worker-base", "160", 160) not in drift
        for name, _, target in drift:
            new, ch = awc.set_agent_max_turns(
                (tmp / name / "config.yaml").read_text(), target)
            assert ch
            (tmp / name / "config.yaml").write_text(new)
        assert awc.read_agent_max_turns((tmp / "worker-admin" / "config.yaml").read_text()) == "160"
        assert awc.read_agent_max_turns((tmp / "manager" / "config.yaml").read_text()) == "60"
        assert awc.read_agent_max_turns((tmp / "worker-reviewer-glm" / "config.yaml").read_text()) == "40"
        rows2 = awc.plan(mapping, tmp)
        assert not [(n, c, t) for n, c, t in rows2 if str(c) != str(t)]


def test_policy_file_is_valid():
    pol = HERE.parents[1] / "state" / "fleet" / "worker_caps.json"
    data = json.loads(pol.read_text())
    assert int(data["min_max_turns"]) >= 120
    assert int(data["tier_floors"]["tier/coding-worker"]) == 160
    assert "manager" in data["managed_globs"]
    assert "worker-reviewer-*" in data["exclude_globs"]


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
