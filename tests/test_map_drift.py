#!/usr/bin/env python3
"""Tests for scripts/fleet/map_drift.py (Phase W2.3)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "md", ROOT / "scripts" / "fleet" / "map_drift.py")
md = importlib.util.module_from_spec(spec)
sys.modules["md"] = md
spec.loader.exec_module(md)


def _write(p: Path, boards):
    p.write_text(json.dumps({"version": 1, "boards": boards}))


def test_build_report_proposes_additions_removals_and_flags(tmp_path):
    maps = {"public": {"fips", "stale"}, "optin": {"merchant-routing"},
            "local": {"admin", "fips"}}
    proven = {"fips", "newpub", "admin"}
    rep = md.build_report(maps, proven)
    assert "newpub" in rep["propose_public_additions"]
    assert "stale" in rep["propose_public_removals"]
    assert "fips" in rep["local_only_but_offloadable"]  # allowlisted AND local
    assert "admin" in rep["local_only_but_offloadable"]  # local but proven public


def test_load_maps_from_files(tmp_path):
    (tmp_path).mkdir(exist_ok=True)
    _write(tmp_path / "public_boards.json", ["a", "b"])
    _write(tmp_path / "private_offload_boards.json", ["c"])
    _write(tmp_path / "local_only_boards.json", ["d"])
    m = md.load_maps(tmp_path)
    assert m == {"public": {"a", "b"}, "optin": {"c"}, "local": {"d"}}


def test_no_drift_reports_clean():
    rep = md.build_report({"public": {"a"}, "optin": set(), "local": set()}, {"a"})
    assert rep["propose_public_additions"] == []
    assert rep["propose_public_removals"] == []
    assert "no drift" in md.format_report(rep)
