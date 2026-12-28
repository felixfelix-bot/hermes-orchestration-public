"""Layer 1 (PLAN-router-monitor-integrity-2026-09-27, F6) — regression tests for
``scripts/ci/lint_gate_capture.py``, the repo-wide ban on vacuous-green gates.

RED-first: written before the linter existed.

The defect being banned (AGENTS.md "Honest gate evidence — no vacuous green"):
    cmd | tail -4; echo "rc=$?"      # $? is *tail*'s status: a red suite reads green
The correct forms that must NOT be flagged:
    set -o pipefail; cmd | tail -4; echo "rc=$?"
    rc=${PIPESTATUS[0]}
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINTER = ROOT / "scripts" / "ci" / "lint_gate_capture.py"


def _load():
    assert LINTER.exists(), f"missing {LINTER}"
    spec = importlib.util.spec_from_file_location("lint_gate_capture", LINTER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _scan(tmp_path, text, name="gate.sh"):
    p = tmp_path / name
    p.write_text(text)
    r = subprocess.run([sys.executable, str(LINTER), "--path", str(p), "--json"],
                       capture_output=True, text=True)
    findings = json.loads(r.stdout) if r.stdout.strip() else []
    return r.returncode, findings


def test_literal_vacuous_green_is_flagged(tmp_path):
    """The exact incident string from AGENTS.md must be flagged."""
    rc, findings = _scan(tmp_path, "#!/bin/bash\ncmd | tail -4; echo $?\n")
    assert rc != 0, "a script captured as `cmd | tail -4; echo $?` must fail the linter"
    assert len(findings) == 1, findings
    assert findings[0]["line"] == 2
    assert findings[0]["rule"] == "vacuous-exit-capture"
    assert "tail -4" in findings[0]["snippet"]


def test_pipefail_form_is_not_flagged(tmp_path):
    """A correct form: pipefail is set, so $? IS the pipeline's status."""
    rc, findings = _scan(
        tmp_path,
        "#!/bin/bash\nset -o pipefail\ncmd | tail -4; echo $?\n")
    assert findings == [], findings
    assert rc == 0


def test_euo_pipefail_form_is_not_flagged(tmp_path):
    rc, findings = _scan(
        tmp_path,
        "#!/bin/bash\nset -euo pipefail\ncmd | tail -4; rc=$?\n")
    assert findings == [], findings


def test_pipestatus_form_is_not_flagged(tmp_path):
    rc, findings = _scan(
        tmp_path,
        "#!/bin/bash\ncmd | tail -4\nrc=${PIPESTATUS[0]}\n")
    assert findings == [], findings


def test_rc_assignment_from_pipeline_is_flagged(tmp_path):
    rc, findings = _scan(tmp_path, "#!/bin/bash\ncmd | tail -20; rc=$?\n")
    assert rc != 0 and findings, "an rc assignment from a pipeline is the same bug"


def test_quoted_echo_rc_is_flagged(tmp_path):
    """The Phase-P wording: `echo \"rc=$?\"` after a pipe."""
    rc, findings = _scan(tmp_path, '#!/bin/bash\ncmd | grep ok; echo "rc=$?"\n')
    assert rc != 0 and findings, findings


def test_head_and_grep_pipes_are_covered(tmp_path):
    _, f1 = _scan(tmp_path, "#!/bin/bash\ncmd | head -5; echo $?\n", "a.sh")
    _, f2 = _scan(tmp_path, "#!/bin/bash\ncmd | grep -q ok; echo $?\n", "b.sh")
    assert f1 and f2


def test_plain_echo_is_not_flagged(tmp_path):
    rc, findings = _scan(tmp_path, "#!/bin/bash\ncmd\nrc=$?\necho $rc\n")
    assert findings == [], findings


def test_pipe_without_status_capture_is_not_flagged(tmp_path):
    """A pipe whose status is never read is not a vacuous green."""
    rc, findings = _scan(tmp_path, "#!/bin/bash\ncmd | tail -4\n")
    assert findings == [], findings


def test_python_shell_true_pipeline_capture_is_flagged(tmp_path):
    rc, findings = _scan(
        tmp_path,
        "import subprocess\n"
        "subprocess.run('pytest -q | tail -4; echo $?', shell=True)\n",
        name="gate.py")
    assert rc != 0 and findings, findings


def test_comment_quoting_the_pattern_is_not_flagged(tmp_path):
    """scripts/ci/run_gate.sh documents the bug in a comment — not a defect."""
    rc, findings = _scan(tmp_path, '#!/bin/bash\n# `cmd | tail -4; echo "rc=$?"` captures tail\n')
    assert findings == [], findings


def test_non_masking_last_stage_is_not_flagged(tmp_path):
    """`printf x | the_gate "$@" ; exit $?` reports the GATE's status: correct."""
    rc, findings = _scan(
        tmp_path,
        '#!/bin/bash\nprintf \'%s\\n\' "$REFS" | "$HOME/.git-hooks/pre-push" "$@"; exit $?\n')
    assert findings == [], findings


def test_regex_alternation_pipe_is_not_flagged(tmp_path):
    """A `\\|` inside a grep pattern is not a pipeline (rebase-fidelity-check.sh)."""
    rc, findings = _scan(
        tmp_path,
        "#!/bin/bash\ngrep -rn '^<<<<<<< \\|^>>>>>>> \\|^=======$' . ; "
        'echo "marker grep exit=$?"\n')
    assert findings == [], findings


def test_python_non_masking_pipeline_is_not_flagged(tmp_path):
    rc, findings = _scan(
        tmp_path,
        "import subprocess\nsubprocess.run('cmd | gate; echo $?', shell=True)\n",
        name="ok.py")
    assert findings == [], findings


def test_scan_of_clean_tree_exits_zero(tmp_path):
    d = tmp_path / "tree"
    d.mkdir()
    (d / "ok.sh").write_text("#!/bin/bash\nset -euo pipefail\ncmd | tail -4; echo $?\n")
    r = subprocess.run([sys.executable, str(LINTER), "--path", str(d), "--json"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and json.loads(r.stdout) == []


def test_baseline_suppresses_known_debt(tmp_path):
    """The repo-wide ban lands with a ratchet: recorded offenders do not fail CI,
    a NEW one does (§4 Layer 1: land the ban without rewriting every offender)."""
    d = tmp_path / "tree"
    d.mkdir()
    f = d / "legacy.sh"
    f.write_text("#!/bin/bash\ncmd | tail -4; echo $?\n")
    base = tmp_path / "baseline.txt"
    r = subprocess.run([sys.executable, str(LINTER), "--path", str(d),
                        "--write-baseline", str(base)], capture_output=True, text=True)
    assert base.exists()
    r2 = subprocess.run([sys.executable, str(LINTER), "--path", str(d),
                         "--baseline", str(base)], capture_output=True, text=True)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    # a new offender is still a failure
    (d / "new.sh").write_text("#!/bin/bash\nother | tail -2; echo $?\n")
    r3 = subprocess.run([sys.executable, str(LINTER), "--path", str(d),
                         "--baseline", str(base)], capture_output=True, text=True)
    assert r3.returncode != 0 and "new.sh" in r3.stdout


def test_repo_wide_scan_reports_a_count_and_our_own_files_are_clean():
    """Card requirement: report how many real offenders exist today. The linter
    must not flag itself or the Layer-1 files it ships with."""
    r = subprocess.run([sys.executable, str(LINTER), "--path", str(ROOT),
                        "--json"], capture_output=True, text=True)
    findings = json.loads(r.stdout)
    assert isinstance(findings, list)
    for f in findings:
        assert f["path"] not in ("scripts/ci/lint_gate_capture.py",), f
        assert not f["path"].startswith("tests/test_lint_gate_capture.py"), f
    assert len(findings) >= 0  # count is reported, not asserted to be zero


def test_self_referential_allowlist_of_layer1_files():
    """The Layer-1 files must scan clean under the linter that ships with them
    (the linter itself is exempt-by-declaration: its own docstring has to quote
    the banned pattern, and its negative tests must contain it)."""
    import json as _json
    files = ["scripts/ci/lint_gate_capture.py",
             "scripts/governance/monitor_hygiene_check.py",
             "scripts/governance/monitor_registry_reconcile.py"]
    for rel in files:
        p = ROOT / rel
        assert p.exists(), rel
        r = subprocess.run([sys.executable, str(LINTER), "--path", str(p), "--json"],
                           capture_output=True, text=True)
        findings = _json.loads(r.stdout) if r.stdout.strip() else []
        assert findings == [], f"{rel} is not clean: {findings}"
