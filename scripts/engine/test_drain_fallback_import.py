"""Regression (2026-10-08): the engine's src/drain_fallback.py must resolve even
when ~/merchant-routing-engine supplies a REGULAR `src` package that shadows the
engine's src/ namespace dir.

The P4 Codex drain-fallback did `from src import drain_fallback` unregistered, so
it loaded the MRE `src` package and raised ImportError on every spatial drain —
silently dead at runtime, while the module-level unit tests (which import the
file directly) passed. This test loads zai_proxy with a decoy `src` package first
on sys.path and asserts the loader registers the engine's own module.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys


def test_drain_fallback_survives_src_shadowing(tmp_path, monkeypatch):
    decoy = tmp_path / "mre"
    (decoy / "src").mkdir(parents=True)
    (decoy / "src" / "__init__.py").write_text("")   # regular package, no drain_fallback
    for k in [m for m in sys.modules if m == "src" or m.startswith("src.")]:
        monkeypatch.delitem(sys.modules, k, raising=False)
    monkeypatch.syspath_prepend(str(decoy))

    engine = pathlib.Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(
        "zai_proxy_drain_test", str(engine / "zai_proxy.py"))
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "zai_proxy_drain_test", mod)
    try:
        spec.loader.exec_module(mod)
    except Exception as exc:  # noqa: BLE001
        import pytest
        pytest.skip(f"zai_proxy not importable in this env: {type(exc).__name__}: {exc}")

    assert "src.drain_fallback" in sys.modules, "drain_fallback not registered"
    from src import drain_fallback
    assert callable(getattr(drain_fallback, "load_config", None))
    assert callable(getattr(drain_fallback, "signaled", None))
