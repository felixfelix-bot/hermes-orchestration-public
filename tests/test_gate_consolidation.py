#!/usr/bin/env python3
"""Gate consolidation tests (2026-09-21).

The legacy `zai-quota-gate.py` / `quota_gate.py` preflight gates were
consolidated into `dispatch-gate.sh`. They are now thin delegating shims that
name NO z.ai key (the retired courtesy key 'friend' must never appear again).

Run: python3 tests/test_gate_consolidation.py
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"

ZAI_SHIM = ENGINE / "zai-quota-gate.py"
QUOTA_SHIM = ENGINE / "quota_gate.py"
DISPATCH_GATE = ENGINE / "dispatch-gate.sh"


def _stub(tmp: Path, *, rc: int, reason: str, name: str = "dispatch-gate.sh") -> Path:
    p = tmp / name
    p.write_text(f"#!/bin/bash\necho {json.dumps(reason)} >&2\nexit {rc}\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


def test_gate_files_have_no_friend_reference():
    for f in (ZAI_SHIM, QUOTA_SHIM, DISPATCH_GATE):
        text = f.read_text()
        assert "friend" not in text, f"{f.name} still references the retired 'friend' key"


def test_zai_shim_allows_with_ours_active_key():
    with tempfile.TemporaryDirectory() as d:
        stub = _stub(Path(d), rc=0, reason="cheap-gate: ALLOW via z.ai quota (ours)")
        env = {**os.environ, "DISPATCH_GATE_BIN": str(stub)}
        r = subprocess.run([sys.executable, str(ZAI_SHIM)], capture_output=True,
                           text=True, env=env, timeout=30)
        assert r.returncode == 0, r.stderr
        verdict = json.loads(r.stdout)
        assert verdict["allowed"] is True
        assert verdict["active_key"] == "ours"


def test_zai_shim_blocks_when_gate_blocks():
    with tempfile.TemporaryDirectory() as d:
        stub = _stub(Path(d), rc=1, reason="cheap-gate: BLOCK no-provider")
        env = {**os.environ, "DISPATCH_GATE_BIN": str(stub)}
        r = subprocess.run([sys.executable, str(ZAI_SHIM)], capture_output=True,
                           text=True, env=env, timeout=30)
        assert r.returncode == 1
        assert json.loads(r.stdout)["allowed"] is False


def test_quota_shim_exit_codes_and_silence():
    with tempfile.TemporaryDirectory() as d:
        allow = _stub(Path(d), rc=0, reason="cheap-gate: ALLOW via fallback-probe",
                      name="allow.sh")
        block = _stub(Path(d), rc=1, reason="cheap-gate: BLOCK no-provider",
                      name="block.sh")
        base = {**os.environ}
        ok = subprocess.run([sys.executable, str(QUOTA_SHIM)], capture_output=True,
                            text=True, env={**base, "DISPATCH_GATE_BIN": str(allow)},
                            timeout=30)
        assert ok.returncode == 0 and ok.stdout.strip() == ""   # silent on allow
        bad = subprocess.run([sys.executable, str(QUOTA_SHIM), "--verbose"],
                             capture_output=True, text=True,
                             env={**base, "DISPATCH_GATE_BIN": str(block)}, timeout=30)
        assert bad.returncode == 1


if __name__ == "__main__":
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
