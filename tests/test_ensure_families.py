#!/usr/bin/env python3
"""Tests for scripts/governance/ensure_families.py (the live gates.json merge).

Why: role 15 seeds gates.json with `force: no`, so a NEW family key in the repo
never reaches an existing live file. The merge must be additive, must never
overwrite an operator value, must be idempotent, and must fail closed on a
corrupt live file (load_gates() fail-closes every gate in that case).

Run: python3 -m pytest tests/test_ensure_families.py -q
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
SCRIPT = ROOT / "scripts" / "governance" / "ensure_families.py"

spec = importlib.util.spec_from_file_location("ensure_families", SCRIPT)
ef = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ef)


def _write(path: Path, obj) -> Path:
    path.write_text(json.dumps(obj) if not isinstance(obj, str) else obj)
    return path


def test_adds_only_missing_keys_and_preserves_operator_values(tmp_path):
    live = _write(tmp_path / "gates.json", {"families": {"glm": "zhipu", "tencent": "OPERATOR"}})
    defaults = _write(tmp_path / "defaults.json",
                      {"families": {"glm": "zhipu", "tencent": "tencent", "hy4": "tencent"}})
    rep = ef.ensure(live, defaults)
    assert rep["changed"] is True
    assert rep["added"] == {"hy4": "tencent"}, rep
    got = json.loads(live.read_text())["families"]
    assert got["tencent"] == "OPERATOR", "an operator value must never be overwritten"
    assert got["hy4"] == "tencent"
    assert got["glm"] == "zhipu"


def test_second_run_is_a_noop(tmp_path):
    live = _write(tmp_path / "gates.json", {"families": {"glm": "zhipu"}})
    defaults = _write(tmp_path / "defaults.json",
                      {"families": {"glm": "zhipu", "tencent": "tencent"}})
    assert ef.ensure(live, defaults)["changed"] is True
    first = live.read_text()
    rep2 = ef.ensure(live, defaults)
    assert rep2["changed"] is False, rep2
    assert live.read_text() == first, "an idempotent run must not rewrite the file"


def test_corrupt_live_file_fails_closed_and_is_untouched(tmp_path):
    live = tmp_path / "gates.json"
    live.write_text("{not json")
    defaults = _write(tmp_path / "defaults.json", {"families": {"tencent": "tencent"}})
    rep = ef.ensure(live, defaults)
    assert rep["changed"] is False
    assert rep["error"], rep
    assert live.read_text() == "{not json", "a corrupt file must not be rewritten"
    r = subprocess.run([sys.executable, str(SCRIPT), "--gates", str(live),
                        "--families", str(defaults), "--json"],
                       capture_output=True, text=True)
    assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)


def test_missing_live_file_is_a_noop_and_other_keys_survive(tmp_path):
    defaults = _write(tmp_path / "defaults.json", {"families": {"tencent": "tencent"}})
    rep = ef.ensure(tmp_path / "absent.json", defaults)
    assert rep["changed"] is False and rep["error"] is None
    live = _write(tmp_path / "gates.json",
                  {"families": {"glm": "zhipu"}, "gates": {"code": ["ci_evidence"]}})
    assert ef.ensure(live, defaults)["changed"] is True
    doc = json.loads(live.read_text())
    assert doc["gates"] == {"code": ["ci_evidence"]}, "unrelated blocks must survive"
    assert doc["families"]["glm"] == "zhipu"


def test_repo_defaults_carry_the_tencent_family_keys():
    """The change's contract: the repo source of truth maps Hy4 to 'tencent'."""
    fams = ef._load_families(ROOT / "scripts" / "governance" / "gates.default.json")
    assert fams.get("tencent") == "tencent"
    assert fams.get("hy4") == "tencent"
    assert fams.get("hunyuan") == "tencent"


def test_boundary_heuristic_gate_maps_tencent_and_hy3_to_one_family(tmp_path):
    """gate_engine.family() must not split the Tencent lineage (the real defect:
    a sibling tencent/hy3 used to derive a DIFFERENT family than hy4)."""
    sys.path.insert(0, str(ROOT / "scripts" / "governance"))
    import gate_engine as ge

    gates = {"families": ef._load_families(ROOT / "scripts" / "governance" / "gates.default.json")}
    assert ge.family("tencent/hy4-preview", gates) == "tencent"
    assert ge.family("tencent/hy3", gates) == "tencent"
    assert ge.family("tencent/hunyuan-a13b-instruct", gates) == "tencent"
    assert ge.family("hy4-preview", gates) == "tencent"


def test_merges_missing_spatial_decision_boards(tmp_path):
    """A NEW top-level list key (spatial_decision_boards) in the defaults must
    reach an existing live gates.json — the same force:no drift the families /
    tag_tiers / code-require merges exist for. Without this the
    `spatial_tag_decision` gate ships inert (no board requires it)."""
    live = _write(tmp_path / "gates.json",
                  {"spatial_decision_boards": ["balloon"]})
    defaults = _write(tmp_path / "defaults.json",
                      {"spatial_decision_boards":
                       ["balloon", "esp32-balloon-integration", "proteomics"]})
    rep = ef.ensure(live, defaults)
    assert rep["changed"] is True, rep
    got = json.loads(live.read_text())["spatial_decision_boards"]
    assert got == ["balloon", "esp32-balloon-integration", "proteomics"], got


def test_spatial_decision_boards_merge_is_additive_and_idempotent(tmp_path):
    live = _write(tmp_path / "gates.json", {})  # key absent entirely
    defaults = _write(tmp_path / "defaults.json",
                      {"spatial_decision_boards": ["balloon", "proteomics"]})
    assert ef.ensure(live, defaults)["changed"] is True
    first = live.read_text()
    rep2 = ef.ensure(live, defaults)
    assert rep2["changed"] is False, rep2
    assert live.read_text() == first
    # An operator can add a board; the merge must never remove it.
    live2 = _write(tmp_path / "g2.json", {"spatial_decision_boards": ["balloon", "myboard"]})
    ef.ensure(live2, defaults)
    assert "myboard" in json.loads(live2.read_text())["spatial_decision_boards"]
