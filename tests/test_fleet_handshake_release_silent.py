#!/usr/bin/env python3
"""Silent-when-idle contract for fleet_handshake_release.py (2026-10-09).

The job is ``no_agent`` with ``deliver=signal:group:<admin-setup>``, so ANY
stdout is delivered verbatim to the operator. The script used to print a
summary line AND the artifact path unconditionally — and since the orphaned
``fleet-offload`` backlog was cleared (stale=0 forever) the daily 07:20 run
pinged the channel with a pure no-op:

    Cronjob Response: fleet-handshake-release
    [handshake-release] DRY-RUN stale=0 released=0
    [handshake-release] wrote /…/fleet-handshake-release-20261009-072101.json

A no-op must now produce EMPTY stdout (the scheduler records it as
``silent (empty output)`` and sends nothing), while a non-empty finding must
still reach the operator.

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \
        tests/test_fleet_handshake_release_silent.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import fleet_handshake_release as fhr  # noqa: E402

ROW = {"board": "balloon", "id": "t_abc123", "winner": "node-b",
       "advertised_held": None, "orphan": True, "reason": "fleet-offload:node-b"}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Redirect state + artifact dirs, and stub the board scan."""
    monkeypatch.setattr(fhr, "STATE", tmp_path / "fleet_queue_state.json")
    monkeypatch.setattr(fhr, "REPO", tmp_path)
    return tmp_path


def _stub(monkeypatch, rows):
    monkeypatch.setattr(fhr, "find_stale", lambda *a, **k: list(rows))
    monkeypatch.setattr(fhr, "release",
                        lambda rws, state, apply=False, ttl=0: [
                            dict(r, applied=bool(apply), result="so") for r in rws])


# ── the regression: an idle dry-run must be SILENT ──────────────────────────
def test_idle_dry_run_prints_nothing(sandbox, monkeypatch, capsys):
    _stub(monkeypatch, [])
    rc = fhr.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert out == "", f"an idle run must be silent, got: {out!r}"


def test_idle_dry_run_writes_no_artifact(sandbox, monkeypatch, capsys):
    _stub(monkeypatch, [])
    fhr.main([])
    capsys.readouterr()
    reports = list((sandbox / "state" / "reports").glob("*.json"))
    assert reports == [], "an idle run must not litter the reports dir"


# ── a real finding must still reach the operator ────────────────────────────
def test_stale_rows_are_reported(sandbox, monkeypatch, capsys):
    _stub(monkeypatch, [ROW])
    rc = fhr.main([])
    out = capsys.readouterr().out
    assert rc == 0
    assert "DRY-RUN stale=1 released=0" in out
    assert "by winner: node-b=1" in out
    assert "approve release: fleet_handshake_release.py --apply" in out
    assert "wrote" in out


def test_apply_reports_and_saves_state(sandbox, monkeypatch, capsys):
    _stub(monkeypatch, [ROW])
    rc = fhr.main(["--apply"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "APPLIED stale=1 released=1" in out
    assert fhr.STATE.exists(), "an applied release must persist state"


# ── explicit operator requests are always honoured ──────────────────────────
def test_json_mode_always_prints(sandbox, monkeypatch, capsys):
    _stub(monkeypatch, [])
    fhr.main(["--json"])
    out = capsys.readouterr().out
    payload = json.loads(out.split("}")[0] + "}") if out.strip().startswith("{") else None
    assert out.strip(), "--json is an explicit request: it must print"
    assert '"stale_total": 0' in out
    assert payload is None or payload["stale_total"] == 0


def test_explicit_artifact_forces_the_write(sandbox, monkeypatch, capsys):
    _stub(monkeypatch, [])
    target = sandbox / "forced.json"
    fhr.main(["--artifact", str(target)])
    capsys.readouterr()
    assert target.exists(), "--artifact is an explicit request: it must be written"
    assert json.loads(target.read_text())["stale_total"] == 0
