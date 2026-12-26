#!/usr/bin/env python3
"""Tests for the idempotent placement-gate patch applier.

The gateway placement gate ships as a unified diff against the fork runtime
(`patches/hermes-agent/max-headroom-placement.patch`). Role 73 applies it to
`~/.hermes/hermes-agent` on every converge, so the apply must be idempotent:
applying an already-applied patch is a no-op, never an error.

Run: python3 -m pytest tests/test_placement_gate_patch.py -q
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import placement_gate_patch as pgp  # noqa: E402

PATCH = """\
diff --git a/gateway/foo.py b/gateway/foo.py
new file mode 100644
index 0000000..8b13789
--- /dev/null
+++ b/gateway/foo.py
@@ -0,0 +1 @@
+print("gate")
"""


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "gateway").mkdir()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def _write_patch(tmp_path: Path) -> Path:
    p = tmp_path / "patch.diff"
    p.write_text(PATCH)
    return p


def test_apply_then_idempotent(tmp_path):
    repo = _repo(tmp_path)
    patch = _write_patch(tmp_path)
    assert pgp.apply_patch(repo, patch) == "applied"
    assert (repo / "gateway" / "foo.py").read_text().strip() == 'print("gate")'
    # second run must be a clean no-op
    assert pgp.apply_patch(repo, patch) == "already"
    assert pgp.apply_patch(repo, patch) == "already"


def test_status_reports_appliable_when_clean(tmp_path):
    repo = _repo(tmp_path)
    patch = _write_patch(tmp_path)
    assert pgp.patch_status(repo, patch) == "appliable"


def test_conflicting_tree_is_reported_unknown(tmp_path):
    repo = _repo(tmp_path)
    (repo / "gateway" / "foo.py").write_text("different content\n")
    patch = _write_patch(tmp_path)
    assert pgp.patch_status(repo, patch) == "unknown"
    assert pgp.apply_patch(repo, patch) == "failed"


def test_missing_patch_is_soft(tmp_path):
    repo = _repo(tmp_path)
    assert pgp.apply_patch(repo, tmp_path / "nope.diff") == "missing"


def test_real_patch_targets_the_fork_runtime():
    real = ROOT / "patches" / "hermes-agent" / "max-headroom-placement.patch"
    assert real.is_file()
    text = real.read_text()
    assert "gateway/fleet_placement.py" in text
    assert "kanban_watchers.py" in text
