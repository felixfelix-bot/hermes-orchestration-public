#!/usr/bin/env python3
"""X-No-Class-Fallback: a review must not be served by a substituted family.

The cross-family review gate is meaningless on a silently-substituted model
(`flat_router.class_fallback_models` + the D-138 sibling fallback land on the
funded DeepSeek lane). Reviews therefore opt out of model substitution per
request; a strict request either serves the requested family or fails closed.

Loads the REPO copy of zai_proxy.py (not the deployed ~/.hermes/bot copy) so the
assertions track this branch. Mirrors tests/test_aux_cap.py's loader.
"""
from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(HERE))

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _zp():
    spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
    zp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(zp)
    return zp


def test_no_class_fallback_header_parsing():
    f = _zp()._resolve_no_class_fallback
    check("ncf_1", f({"X-No-Class-Fallback": "1"}) is True)
    check("ncf_true", f({"X-No-Class-Fallback": "true"}) is True)
    check("ncf_on", f({"X-No-Class-Fallback": "ON"}) is True)
    check("ncf_yes", f({"X-No-Class-Fallback": " yes "}) is True)
    check("ncf_missing", f({}) is False)
    check("ncf_0", f({"X-No-Class-Fallback": "0"}) is False)
    check("ncf_none", f(None) is False)


def test_strict_mode_suppresses_substitution():
    zp = _zp()
    # A model that DOES carry a class/static fallback still returns nothing when
    # substitution is disallowed — fail closed, never a different family.
    check("strict_none",
          zp._resolve_fallback_model("deepseek/deepseek-flash",
                                     allow_substitution=False) == (None, []))
    # The default preserves existing behavior (substitution allowed).
    sig = inspect.signature(zp._resolve_fallback_model)
    check("default_allow", sig.parameters["allow_substitution"].default is True)


def test_call_site_threads_the_flag():
    src = (HERE / "zai_proxy.py").read_text()
    check("header_resolved", "_resolve_no_class_fallback(self.headers)" in src)
    check("strict_early_return", "if not allow_substitution:" in src)
    check("wired_at_call_site", "allow_substitution=not getattr(" in src)


if __name__ == "__main__":
    test_no_class_fallback_header_parsing()
    test_strict_mode_suppresses_substitution()
    test_call_site_threads_the_flag()
    print(f"\n{PASS} checks passed")
