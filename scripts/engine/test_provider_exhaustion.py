#!/usr/bin/env python3
"""Regression tests for T3 ``_record_provider_exhaustion`` in ``zai_proxy``.

The provider-exhaustion 503 path used to be visible only in board logs. The
recorder persists every such failure to ``provider_exhaustion`` in the usage DB
so the signal is learnable. Invariants pinned here:

  * a row is written with (ts, model, candidates-json, egress_hint),
  * the table is created on demand (idempotent),
  * the recorder NEVER raises into the request path (bad/unwritable DB).

Run: ~/.hermes/hermes-agent/venv/bin/python -m pytest scripts/engine/test_provider_exhaustion.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _load_zai_proxy():
    mod = sys.modules.get("zai_proxy")
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zai_proxy"] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load_zai_proxy()


def test_records_a_row_with_all_fields(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(zp, "USAGE_DB", db)
    zp._record_provider_exhaustion("glm-5.3", ["glm-5.3", "glm-4.6"], "ppq")
    rows = sqlite3.connect(db).execute(
        "SELECT model, candidates, egress_hint FROM provider_exhaustion").fetchall()
    assert rows == [("glm-5.3", json.dumps(["glm-5.3", "glm-4.6"]), "ppq")]


def test_defaults_are_safe(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(zp, "USAGE_DB", db)
    zp._record_provider_exhaustion("glm-5.3")
    row = sqlite3.connect(db).execute(
        "SELECT model, candidates, egress_hint FROM provider_exhaustion").fetchone()
    assert row == ("glm-5.3", "[]", "")


def test_idempotent_table_and_multiple_rows(tmp_path, monkeypatch):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(zp, "USAGE_DB", db)
    zp._record_provider_exhaustion("a")
    zp._record_provider_exhaustion("b")
    assert sqlite3.connect(db).execute(
        "SELECT COUNT(*) FROM provider_exhaustion").fetchone()[0] == 2


def test_never_raises_on_unwritable_db(monkeypatch):
    monkeypatch.setattr(zp, "USAGE_DB", Path("/proc/nonexistent/usage.db"))
    zp._record_provider_exhaustion("glm-5.3", ["x"], "y")  # must not raise
