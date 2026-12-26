#!/usr/bin/env python3
"""Tests for the loss-aware state.db auto-repair decision core."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("state_db_health", FLEET / "state_db_health.py")
repair = _load("state_db_autorepair", FLEET / "state_db_autorepair.py")


def test_parse_recovery_report():
    rep = repair.parse_recovery_report({
        "complete": False, "verified": True,
        "verification": {"healthy": True, "loss_detected": False,
                         "table_counts": {"messages": 1234, "sessions": 7}}})
    assert rep == {"complete": False, "verified": True, "healthy": True,
                   "loss_detected": False, "messages": 1234, "sessions": 7}


def test_parse_recovery_report_empty():
    rep = repair.parse_recovery_report(None)
    assert rep["messages"] == 0 and rep["loss_detected"] is False


def test_pick_best_prefers_lossless():
    entries = [
        {"ok": True, "loss_detected": True, "healthy": True, "messages": 900, "source": "partial"},
        {"ok": True, "loss_detected": False, "healthy": True, "messages": 500, "source": "clean"},
        {"ok": False, "loss_detected": False, "healthy": True, "messages": 1000, "source": "failed"},
    ]
    assert repair.pick_best(entries)["source"] == "clean"


def test_pick_best_none_when_all_failed():
    assert repair.pick_best([{"ok": False}, {"ok": False}]) is None


def test_may_apply_requires_lossless():
    policy = {"require_lossless": True}
    partial = {"verified": True, "healthy": True, "loss_detected": True, "messages": 10}
    lossless = {"verified": True, "healthy": True, "loss_detected": False, "messages": 10}
    assert repair.may_apply(policy, partial)[0] is False
    assert repair.may_apply(policy, lossless)[0] is True
    assert repair.may_apply(policy, None)[0] is False
    assert repair.may_apply(policy, {"verified": False, "healthy": True,
                                     "loss_detected": False, "messages": 10})[0] is False


def test_collect_candidates_excludes_sidecars(tmp_path):
    live = tmp_path / "state.db"
    live.write_bytes(b"x")
    (tmp_path / "state.db.snap-10").write_bytes(b"x")
    (tmp_path / "state.db.snap-10-wal").write_bytes(b"x")
    (tmp_path / "state.db.malformed-backup-20260928_101035").write_bytes(b"x")
    cands = repair.collect_candidates(
        live, ["state.db.snap-*", "state.db.malformed-backup-*"])
    names = {p.name for p in cands}
    assert names == {"state.db", "state.db.snap-10",
                     "state.db.malformed-backup-20260928_101035"}


def test_policy_file_is_valid_json():
    import json
    cfg = json.loads((ROOT / "state" / "fleet" / "state_db_guard.json").read_text())
    for key in ("enabled", "require_lossless", "budget", "cooldown_s",
                "candidate_globs"):
        assert key in cfg, key
