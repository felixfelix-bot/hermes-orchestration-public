"""Tests for scripts/fleet/cost_hold_value.py (cost-hold concurrency policy)."""
import importlib.util
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "chv", ROOT / "scripts" / "fleet" / "cost_hold_value.py")
chv = importlib.util.module_from_spec(spec)
sys.modules["chv"] = chv
spec.loader.exec_module(chv)

POLICY = {
    "enabled": True,
    "until": "2026-09-24T05:00:00Z",
    "max_parallel_jobs": 1,
    "base_max_parallel_jobs": 2,
}


def test_active_hold_caps_concurrency():
    now = datetime(2026, 9, 20, tzinfo=timezone.utc)
    assert chv.hold_active(POLICY, now) is True
    assert chv.effective_max_parallel_jobs(POLICY, now) == 1


def test_expired_hold_restores_base():
    now = datetime(2026, 9, 24, 5, 0, 1, tzinfo=timezone.utc)
    assert chv.hold_active(POLICY, now) is False
    assert chv.effective_max_parallel_jobs(POLICY, now) == 2


def test_boundary_is_exclusive():
    now = datetime(2026, 9, 24, 5, 0, 0, tzinfo=timezone.utc)
    assert chv.hold_active(POLICY, now) is False


def test_disabled_hold_is_inactive():
    assert chv.effective_max_parallel_jobs({**POLICY, "enabled": False}) == 2


def test_enabled_without_deadline_stays_on():
    assert chv.effective_max_parallel_jobs({"enabled": True}) == 1


def test_cli_prints_value(tmp_path, capsys):
    p = tmp_path / "cost_hold.json"
    p.write_text(json.dumps(POLICY))
    rc = chv.main([str(p), "--now", "2026-09-20T00:00:00Z"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "1"
