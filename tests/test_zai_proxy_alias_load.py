#!/usr/bin/env python3
"""Regression: the zai_proxy module-identity alias must survive a load under a
module name that is NOT registered in ``sys.modules``.

Regression for commit ``0ff3bbac`` (PR #296) "harden(router): unconditional
alias (all import names) + fail-loud assert".  That commit moved the alias out
of the ``if __name__ == "__main__":`` guard and made it index ``sys.modules``
unguarded::

    sys.modules.setdefault("zai_proxy", sys.modules[__name__])

``spec.loader.exec_module()`` does NOT insert the module into ``sys.modules``,
so a loader that uses ``spec_from_file_location("zp", …)`` has no ``zp`` entry
and the argument evaluation raises ``KeyError: 'zp'`` — killing every test that
loads the router that way (``test_delivery_health``, ``test_dialable_cost``,
``test_model_fallback``, ``test_or_cache_pin``, ``test_latch_readmit``).

The fix must keep the alias for the real entrypoint and for normal imports
(where the name *is* registered), keep the fail-loud ``__main__`` identity
check, and simply skip the binding when there is no canonical module to bind.

Run: python3 -m pytest tests/test_zai_proxy_alias_load.py -q
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"

# Resolve sibling modules (flat_router, router_state, …) to THIS worktree.
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))


def _exec_under_unregistered_name(name: str):
    """Load zai_proxy.py under ``name`` WITHOUT ever adding it to sys.modules.

    This mirrors exactly how tests/test_delivery_health.py:17-18 and
    tests/test_dialable_cost.py:21 do it:
        spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    ``module_from_spec`` + ``exec_module`` deliberately do not register the
    module, which is what made the unconditional alias blow up.
    """
    assert name not in sys.modules, f"{name!r} unexpectedly pre-registered"
    spec = importlib.util.spec_from_file_location(name, ENG / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # <- raised KeyError at 0ff3bbac
    return mod


def test_exec_under_unregistered_name_does_not_raise():
    # RED at 0ff3bbac..HEAD: `KeyError: 'zp_unregistered'` from line 37.
    mod = _exec_under_unregistered_name("zp_unregistered")
    assert Path(mod.__file__).resolve() == (ENG / "zai_proxy.py").resolve()
    # The alias is intentionally skipped when there is no canonical module to
    # bind: nothing was registered, so nothing gets aliased.
    assert "zp_unregistered" not in sys.modules


def test_canonical_alias_bound_after_normal_import():
    # A normal import registers the module name, so the alias still binds and
    # sys.modules["zai_proxy"] is the very module returned by the import.
    import zai_proxy  # noqa: E402  (engine dir is on sys.path above)

    assert sys.modules["zai_proxy"] is zai_proxy


def test_entrypoint_guard_still_fires():
    # Run the REAL systemd entrypoint with serving disabled: it asserts the
    # identity binding and prints a marker. The fail-loud guard must still fire
    # (do not weaken it to a bare `assert`).
    env = dict(os.environ, ZAI_PROXY_NO_SERVE="1")
    r = subprocess.run(
        [sys.executable, str(ENG / "zai_proxy.py")],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ENG),
        timeout=180,
    )
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    # The NO_SERVE hook logs loudly first, then the alias marker.
    assert "[test-hook]" in r.stdout and "NOT serving" in r.stdout, r.stdout[-2000:]
    assert "ZAI_PROXY_ALIAS_OK" in r.stdout, r.stdout[-2000:]
