#!/usr/bin/env python3
"""Tests for D-138 model fallback (healthy different model)."""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

import flat_router  # noqa: E402

spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec); spec.loader.exec_module(zp)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


class C:
    def __init__(self, name, cost, model=None):
        self.name = name
        self.effective_cost = cost
        self.model = model or name
        self.dispatch_fn = lambda *a, **k: True


def main():
    real_sp = flat_router.select_provider

    # _candidates_deliverable
    check("finite_deliverable",
          zp._candidates_deliverable([C("deepseek", 0.05)]))
    check("inf_not_deliverable",
          not zp._candidates_deliverable(
              [C("deepinfra", float("inf")), C("openrouter", float("inf"))]))
    check("empty_not_deliverable", not zp._candidates_deliverable([]))
    check("fallback_only_not_deliverable",
          not zp._candidates_deliverable([C("fallback", float("inf"))]))

    with tempfile.TemporaryDirectory() as d:
        cfg = Path(d) / "model_fallbacks.json"
        zp._FALLBACKS_PATH = str(cfg)
        zp._FALLBACKS_CACHE["mtime"] = 0.0
        zp._FALLBACKS_CACHE["map"] = {}
        check("default_map_when_missing",
              "deepseek/deepseek-flash" in zp._load_model_fallbacks())

        cfg.write_text(json.dumps({"primary/x": ["fb/a", "fb/b"]}))
        zp._FALLBACKS_CACHE["mtime"] = 0.0
        got = zp._load_model_fallbacks()
        check("reads_config", got.get("primary/x") == ["fb/a", "fb/b"])

        # first fallback deliverable
        flat_router.select_provider = lambda model=None, caller_class="internal": (
            [C("ollama_cloud", 0.02)] if model == "fb/a"
            else [C("x", float("inf"))])
        m, cands = zp._resolve_fallback_model("primary/x")
        check("picks_first_healthy", m == "fb/a" and cands[0].name == "ollama_cloud")

        # first inf, second deliverable
        def sp2(model=None, caller_class="internal"):
            return ([C("deepinfra", float("inf"))] if model == "fb/a"
                    else [C("chutes", 0.09)])
        flat_router.select_provider = sp2
        m, cands = zp._resolve_fallback_model("primary/x")
        check("skips_unhealthy_fallback", m == "fb/b" and cands[0].name == "chutes")

        # none deliverable
        flat_router.select_provider = lambda model=None, caller_class="internal": [
            C("z", float("inf"))]
        m, cands = zp._resolve_fallback_model("primary/x")
        check("none_healthy", m is None and cands == [])

        # unmapped primary
        check("unmapped_primary",
              zp._resolve_fallback_model("not/mapped") == (None, []))

    flat_router.select_provider = real_sp
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
