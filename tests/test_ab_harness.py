#!/usr/bin/env python3
"""Tests for the OpenCode vs pi A/B fixture harness."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "scripts/eval/ab_harness.py"
SUITE = ROOT / "state/eval/ab_tasks.json"


def _fake(path: Path, leg: str) -> Path:
    path.write_text(f"""#!/usr/bin/env python3
import os, pathlib
log = os.environ.get("AB_TEST_LOG")
if log:
    with open(log, "a") as fh:
        fh.write("{leg}\\n")
if os.environ.get("AB_FIX_{leg.upper()}") == "1":
    pathlib.Path("answer.txt").write_text("correct\\n")
print('{{"usage":{{"input_tokens":10,"output_tokens":5,"cost":0.01}}}}')
""")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _suite(tmp_path: Path, n=2) -> Path:
    tasks = [{"id": f"t{i}", "prompt": "write correct",
              "files": {"answer.txt": ""},
              "hidden_files": {"check.py": "assert open('answer.txt').read().strip() == 'correct'\n"},
              "test_cmd": "python3 check.py"} for i in range(n)]
    p = tmp_path / "tasks.json"
    p.write_text(json.dumps({"tasks": tasks}))
    return p


def _run(tmp_path, opencode, pi, env_extra):
    out = tmp_path / "report.json"
    md = tmp_path / "report.md"
    res = subprocess.run([
        sys.executable, str(HARNESS), "--tasks", str(_suite(tmp_path)),
        "--work-root", str(tmp_path / "work"), "--out", str(out), "--markdown", str(md),
        "--timeout", "20", "--opencode-bin", str(opencode), "--pi-bin", str(pi),
    ], capture_output=True, text=True, env={**os.environ, **env_extra})
    assert res.returncode == 0, res.stderr
    return json.loads(out.read_text()), md.read_text(), res


def test_harness_alternates_order_grades_hidden_tests_and_reports(tmp_path):
    node = tmp_path / "node"
    node.write_text("#!/bin/sh\necho v22.14.0\n")
    node.chmod(0o755)
    oc = _fake(tmp_path / "oc", "opencode")
    pi = _fake(tmp_path / "pi", "pi")
    log = tmp_path / "order.log"
    report, md, _ = _run(tmp_path, oc, pi, {
        "AB_TEST_LOG": str(log), "AB_FIX_OPENCODE": "1", "AB_FIX_PI": "0",
        "HERMES_PI_NODE": str(node)})
    # t0: opencode then pi; t1: pi then opencode (alternating).
    assert log.read_text().splitlines() == ["opencode", "pi", "pi", "opencode"]
    assert report["summary"]["opencode"]["passed"] == 2
    assert report["summary"]["pi"]["passed"] == 0
    assert report["summary"]["opencode"]["pass_rate"] == 1.0
    assert report["decision"]["winner"] == "opencode"
    assert report["decision"]["reason"] == "pass_rate"
    assert "| opencode | 2 | 2 |" in md
    for r in report["runs"]:
        assert r["usage"]["input_tokens"] == 10
        assert r["usage"]["cost_usd"] == 0.01


def test_extract_usage_understands_pi_and_opencode_shapes():
    import importlib.util
    spec = importlib.util.spec_from_file_location("ab_mod", HARNESS)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    pi = ('{"type":"message","message":{"usage":{"input":134,"output":60,'
          '"cacheRead":1920,"cacheWrite":0,"totalTokens":2114,'
          '"cost":{"input":0,"output":0,"cacheRead":0,"total":0}}}}\n'
          '{"type":"message","message":{"usage":{"input":10,"output":5,'
          '"cacheRead":0,"totalTokens":15,"cost":{"total":0}}}}\n')
    u = m.extract_usage(pi)
    assert u["input_tokens"] == 144 and u["output_tokens"] == 65 and u["cache_tokens"] == 1920
    oc = ('{"type":"step_finish","part":{"tokens":{"input":100,"output":20,'
          '"reasoning":0,"cache":{"read":300,"write":10}},"cost":0.002}}\n')
    u2 = m.extract_usage(oc)
    assert u2["input_tokens"] == 100 and u2["output_tokens"] == 20
    assert u2["cache_tokens"] == 300 and u2["cost_usd"] == 0.002


def test_harness_single_leg_and_fixture_suite_schema(tmp_path):
    oc = _fake(tmp_path / "oc", "opencode")
    pi = _fake(tmp_path / "pi", "pi")
    report, _, _ = _run(tmp_path, oc, pi, {"AB_FIX_OPENCODE": "1"})
    assert report["summary"]["pi"]["passed"] == 0  # default fixture unfixed
    suite = json.loads(SUITE.read_text())
    assert len(suite["tasks"]) >= 5
    for t in suite["tasks"]:
        assert t["prompt"] and t["files"] and t["hidden_files"] and t["test_cmd"]
        assert t["id"]
