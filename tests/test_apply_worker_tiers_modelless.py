#!/usr/bin/env python3
"""PR1c — apply_worker_tiers must not crash on a profile with no model block.

Live defect (2026-10-17, IaC gate 6 read-back): the role-25 converge task ran
`apply_worker_tiers.py --apply`, which crashed with
`ValueError: no model.default found` on profiles that have NO `model:` block
(`worker-base`, `worker-nid`, `worker-routing`). The exception aborted the whole
loop, so NOTHING was written and 26 worker profiles (including the 3 spatial
workers) stayed drifted — the converge task reported `changed` but the drift
assertion then failed with the same 26.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import apply_worker_tiers as awt  # noqa: E402


def test_set_model_default_no_model_block_does_not_raise():
    """A config with no model.default returns (text, False) — never raises."""
    text = "onboarding:\n  seen:\n    tool_progress_prompt: true\n"
    out, changed = awt.set_model_default(text, "tier/coding-worker")
    assert changed is False
    assert out == text


def test_apply_does_not_abort_on_modelless_profile(tmp_path, capsys):
    """--apply must converge the profiles it can and NOT crash on a billion
    a modelless one; the spatial worker must end up on its tier."""
    prof = tmp_path / "profiles"
    # a profile with a model block that needs converging
    d = prof / "worker-pcb"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: deepseek/deepseek-v4-flash\n")
    # a profile with NO model block (the crash trigger)
    d2 = prof / "worker-base"; d2.mkdir(parents=True)
    (d2 / "config.yaml").write_text("onboarding:\n  seen:\n    x: true\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({
        "default": "tier/coding-worker",
        "overrides": {"worker-pcb": "tier/spatial-worker"},
    }))
    rc = awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--apply"])
    assert rc == 0, "apply must not crash on a modelless profile"
    assert "tier/spatial-worker" in (prof / "worker-pcb" / "config.yaml").read_text()
    # the modelless profile is left untouched
    assert "tier/coding-worker" not in (prof / "worker-base" / "config.yaml").read_text()


def test_apply_then_check_is_clean(tmp_path):
    """After --apply, --check reports no drift for convergent profiles."""
    prof = tmp_path / "profiles"
    for name, model in [("worker-pcb", "deepseek/deepseek-v4-flash"),
                        ("worker-proteomics", "deepseek/deepseek-v4-flash")]:
        d = prof / name; d.mkdir(parents=True)
        (d / "config.yaml").write_text(f"model:\n  default: {model}\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker", "overrides": {
        "worker-pcb": "tier/spatial-worker",
        "worker-proteomics": "tier/vision-plot"}}))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--apply"]) == 0
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check"]) == 0
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check-spatial"]) == 0


def test_modelless_profile_is_not_drift(tmp_path, capsys):
    """A profile with no model block inherits — --check must NOT fail on it."""
    prof = tmp_path / "profiles"
    d = prof / "worker-base"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("onboarding:\n  seen:\n    x: true\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker"}))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check"]) == 0
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check-spatial"]) == 0


def test_real_drift_still_fails_check(tmp_path):
    prof = tmp_path / "profiles"
    d = prof / "worker-pcb"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check"]) == 1
    assert awt.main(["--map", str(mp), "--profiles-dir", str(prof), "--check-spatial"]) == 1


def test_read_model_default_ignores_agent_default(tmp_path):
    """Review R1: an earlier `agent.default` must NOT be read as model.default."""
    d = tmp_path / "profiles" / "worker-pcb"; d.mkdir(parents=True)
    (d / "config.yaml").write_text(
        "agent:\n  default: assistant\nmodel:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    rows = awt.plan(json.loads(mp.read_text()), tmp_path / "profiles")
    assert rows == [("worker-pcb", "deepseek/deepseek-v4-flash",
                     "tier/spatial-worker")]
    # the concrete model pin is real drift and must be caught
    assert awt.main(["--map", str(mp), "--profiles-dir", str(tmp_path / "profiles"),
                     "--check"]) == 1
    assert awt.main(["--map", str(mp), "--profiles-dir", str(tmp_path / "profiles"),
                     "--check-spatial"]) == 1


def test_read_model_default_agent_only_is_modelless(tmp_path):
    """A profile with only an agent.default has no model.default (inherits)."""
    d = tmp_path / "profiles" / "worker-base"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("agent:\n  default: assistant\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker"}))
    rows = awt.plan(json.loads(mp.read_text()), tmp_path / "profiles")
    assert rows == [("worker-base", "?", "tier/coding-worker")]
    assert awt.main(["--map", str(mp), "--profiles-dir", str(tmp_path / "profiles"),
                     "--check"]) == 0


def test_read_model_default_skips_nested_model_agent_default():
    """Review R2: a nested model.agent.default must NOT be read as model.default."""
    text = "model:\n  agent:\n    default: nested/wrong\n  default: tier/spatial-worker\n"
    assert awt._read_model_default(text) == "tier/spatial-worker"


def test_read_model_default_strips_quotes_and_comment():
    """Review R2: quotes/comment on the value must be stripped."""
    assert awt._read_model_default("model:\n  default: 'tier/spatial-worker' # ok\n") \
        == "tier/spatial-worker"


def test_read_model_default_inline_flow_map_is_parsed(tmp_path):
    """The YAML parser handles an inline flow map; a concrete value there is real
    drift (not silently clean)."""
    assert awt._read_model_default("model: {default: tier/spatial-worker}\n") \
        == "tier/spatial-worker"
    d = tmp_path / "profiles" / "worker-pcb"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("model: {default: deepseek/deepseek-v4-flash}\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(tmp_path / "profiles"),
                     "--check"]) == 1


def test_read_model_default_four_space_indent():
    """Review R3: 4-space indentation is valid and must be read."""
    assert awt._read_model_default("model:\n    default: tier/worker-heavy\n") \
        == "tier/worker-heavy"


def test_read_model_default_quoted_value_with_hash():
    """Review R3: a '#' inside quotes is part of the value, not a comment."""
    assert awt._read_model_default("model:\n  default: 'tier/worker-heavy #variant'\n") \
        == "tier/worker-heavy #variant"


def test_read_model_default_top_level_only_ignores_later_default():
    """A `default:` outside the model block is ignored."""
    text = "agent:\n  default: assistant\nmodel:\n  default: tier/worker-heavy\n"
    assert awt._read_model_default(text) == "tier/worker-heavy"


def test_read_model_default_decodes_double_quoted_escape():
    """Review R6: a double-quoted YAML scalar with an escape decodes to the value."""
    assert awt._read_model_default('model:\n  default: "\\u0074ier/spatial-worker"\n') \
        == "tier/spatial-worker"


def test_read_model_default_quoted_key(tmp_path):
    """Review R7: a quoted key `"default":` is valid YAML and must be read."""
    assert awt._read_model_default('model:\n  "default": tier/spatial-worker\n') \
        == "tier/spatial-worker"


def test_override_profile_is_scanned(tmp_path):
    """Review R7: a profile named in overrides (not worker-*) must be scanned."""
    d = tmp_path / "profiles" / "astra-consultant"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"astra-consultant": "tier/visual-consultant"}}))
    names = [n for n, _c, _t in awt.plan(json.loads(mp.read_text()), tmp_path / "profiles")]
    assert "astra-consultant" in names


def test_excluding_a_spatial_worker_fails_check_spatial(tmp_path):
    """Review R8: exclude_globs must not be able to disarm the spatial guard."""
    d = tmp_path / "profiles" / "worker-pcb"; d.mkdir(parents=True)
    (d / "config.yaml").write_text("model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "exclude_globs": ["worker-pcb"],
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(tmp_path / "profiles"),
                     "--check-spatial"]) == 1


def test_read_model_default_ignores_nested_model_key(tmp_path):
    """Review R5: a nested `agent.model.default` must not shadow the top-level
    `model.default`."""
    text = ("agent:\n  model:\n    default: deepseek/deepseek-v4-flash\n"
            "model:\n  default: tier/spatial-worker\n")
    assert awt._read_model_default(text) == "tier/spatial-worker"
    # and the concrete top-level pin (with a nested tier) is caught as drift
    d = tmp_path / "profiles" / "worker-pcb"; d.mkdir(parents=True)
    (d / "config.yaml").write_text(
        "agent:\n  model:\n    default: tier/spatial-worker\n"
        "model:\n  default: deepseek/deepseek-v4-flash\n")
    mp = tmp_path / "map.json"
    mp.write_text(json.dumps({"default": "tier/coding-worker",
                              "overrides": {"worker-pcb": "tier/spatial-worker"}}))
    assert awt.main(["--map", str(mp), "--profiles-dir", str(tmp_path / "profiles"),
                     "--check"]) == 1
