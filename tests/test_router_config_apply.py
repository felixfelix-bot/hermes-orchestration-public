#!/usr/bin/env python3
"""Tests for router_config_apply.py (D-134)."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(HERE))
import model_registry  # noqa: E402
spec = importlib.util.spec_from_file_location("rca", HERE / "router_config_apply.py")
rca = importlib.util.module_from_spec(spec); spec.loader.exec_module(rca)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


CFG = """\
model:
  default: deepseek-flash
  provider: zai
  base_url: http://localhost:9099
compression:
  enabled: true
  abort_on_summary_failure: true
auxiliary:
  vision:
    provider: zai
    model: glm-4.6v
    base_url: http://127.0.0.1:9099
  compression:
    provider: auto
    model: deepseek-flash
    base_url: ''
  goal_judge:
    provider: zai
    model: deepseek/deepseek-flash
    base_url: http://127.0.0.1:9099
  title_generation:
    provider: auto
    model: ''
    base_url: ''
"""


def main():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "config.yaml"
        p.write_text(CFG)
        n = rca.apply(p, "deepseek/deepseek-flash", "http://127.0.0.1:9099")
        t = p.read_text()
        check("model_default", "default: deepseek/deepseek-flash" in t)
        check("abort_true_preserved", "abort_on_summary_failure: true" in t)
        check("abort_not_flipped", "abort_on_summary_failure: false" not in t)
        # compression aux base_url set + model canonical
        aux = t.split("auxiliary:", 1)[1]
        check("compression_base_url", "http://127.0.0.1:9099" in aux)
        check("compression_model", "model: deepseek/deepseek-flash" in aux)
        # vision left alone
        vis = aux.split("vision:", 1)[1].split("compression:", 1)[0]
        check("vision_model_kept", "model: glm-4.6v" in vis)
        # title_generation model filled
        check("title_model", "deepseek/deepseek-flash" in aux.split("title_generation:", 1)[1])
        check("changed_first", n > 0)
        # idempotent
        n2 = rca.apply(p, "deepseek/deepseek-flash", "http://127.0.0.1:9099")
        check("idempotent", n2 == 0)
        check("missing_file", rca.apply(Path(d) / "nope.yaml", "x", "y") == -1)
        # 2026-10-10: the `compression` (summary) flow uses the dedicated
        # compression model, while other aux flows keep the profile tier.
        p2 = Path(d) / "config2.yaml"
        p2.write_text(CFG)
        rca.apply(p2, "tier/manager-min", "http://127.0.0.1:9099",
                  compression_model="deepseek/deepseek-flash")
        t2 = p2.read_text()
        _comp = t2.split("compression:", 1)[1].split("title_generation:", 1)[0]
        check("model_default_is_profile_tier", "default: tier/manager-min" in t2)
        check("compression_uses_dedicated_model",
              "model: deepseek/deepseek-flash" in _comp)
        check("other_aux_uses_profile_tier",
              "tier/manager-min" in t2.split("title_generation:", 1)[1])
        # 2026-12-25: goal_judge/compression tier convergence from desired config
        p4 = Path(d) / "config4.yaml"
        p4.write_text(CFG)
        rca.apply(p4, "tier/fleet-3", "http://127.0.0.1:9099",
                  compression_model="tier/compression-1m",
                  goal_judge_model="tier/aux-judge")
        t4 = p4.read_text()
        comp4 = t4.split("compression:", 1)[1].split("goal_judge:", 1)[0]
        gj4 = t4.split("goal_judge:", 1)[1].split("title_generation:", 1)[0]
        check("compression_tier_applied", "model: tier/compression-1m" in comp4)
        check("goal_judge_tier_applied", "model: tier/aux-judge" in gj4)
        check("goal_judge_base_url_present", "base_url: http://127.0.0.1:9099" in gj4)
        # The imperative router writer must not own this config key: both
        # values are preserved. Config-as-code owns fail-loud.
        p3 = Path(d) / "config3.yaml"
        p3.write_text(CFG.replace("abort_on_summary_failure: true",
                                  "abort_on_summary_failure: false"))
        rca.apply(p3, "deepseek/deepseek-flash", "http://127.0.0.1:9099")
        check("abort_false_preserved",
              "abort_on_summary_failure: false" in p3.read_text())
    # Phase M3: the default model comes from the registry, not a literal.
    check("registry_default_nonempty", bool(rca._registry_default_model()))
    check("registry_default_is_registry_value",
          rca._registry_default_model() == model_registry.fallback_model("tier/coding-worker"))
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
