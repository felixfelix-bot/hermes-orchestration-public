#!/usr/bin/env python3
"""Aux price-cap + caller-class tests (D-133)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(HERE))
import flat_router as fr  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


class C:
    def __init__(self, cost):
        self.effective_cost = cost

    def __repr__(self):
        return f"C({self.effective_cost})"


def test_apply_aux_cap():
    cands = [C(0.05), C(0.30), C(0.80)]
    # internal unaffected
    check("internal_untouched", fr.apply_aux_cap(cands, "internal") == cands)
    # aux: keep <= soft
    check("aux_soft", [c.effective_cost for c in fr.apply_aux_cap(cands, "aux", soft=0.2, hard=0.5)] == [0.05])
    # aux: nothing under soft -> allow up to hard
    hard = fr.apply_aux_cap([C(0.30), C(0.80)], "aux", soft=0.2, hard=0.5)
    check("aux_hard_fallback", [c.effective_cost for c in hard] == [0.30])
    # aux: none under hard -> keep all (never 503 aux)
    allc = [C(0.9), C(1.5)]
    keep = fr.apply_aux_cap(allc, "aux", soft=0.2, hard=0.5)
    check("aux_all_above_hard_keeps_all", [c.effective_cost for c in keep] == [0.9, 1.5])
    check("aux_empty", fr.apply_aux_cap([], "aux") == [])


def test_resolve_caller_class():
    spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
    zp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(zp)
    f = zp._resolve_caller_class
    check("cc_default", f({}) == "internal")
    check("cc_sold", f({"X-Priority": "sold"}) == "sold")
    check("cc_internal", f({"X-Priority": "internal"}) == "internal")
    check("cc_compression", f({"X-Task-Type": "compression"}) == "aux")
    check("cc_aux", f({"X-Task-Type": "auxiliary"}) == "aux")
    check("cc_unknown", f({"X-Priority": "weird"}) == "internal")


if __name__ == "__main__":
    test_apply_aux_cap()
    test_resolve_caller_class()
    print(f"\n{PASS} checks passed")
