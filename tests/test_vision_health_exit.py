"""vision-health-watchdog must exit 0 when it completes a check.

Regression (2026-10-10, cron b97eb50fc14e 'vision-health-watchdog', no_agent,
deliver=local, schedule `0 */4 * * *`): main() returned 1 whenever the check
found issues. That is a REPORT, not a failure — but the scheduler records
`failed`, and cron-failure-breaker pauses a job after 2 consecutive failures.
So a genuine, actionable vision outage would silence the very watchdog that
detects it.

The finding is not lost: write_state() persists it to
~/.hermes/bot/vision_health.json for other crons to consult, and the
diagnostics are still printed to stdout.

Contract asserted here: a COMPLETED check exits 0 — healthy or with findings.
Non-zero is reserved for "the monitor itself could not run".
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "state" / "manager" / "scripts" / "vision_health_check.py"


def load_module():
    spec = importlib.util.spec_from_file_location("vision_health_check_under_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mod(tmp_path, monkeypatch):
    m = load_module()
    # Never touch the real state file or the real config.
    monkeypatch.setattr(m, "STATE_PATH", tmp_path / "vision_health.json")
    monkeypatch.setattr(m, "load_vision_config", lambda: {"smoke_test": True})
    monkeypatch.setattr(m, "check_proxy", lambda: [])
    # Layer 3 does a real HTTP call to the proxy — never from a unit test.
    monkeypatch.setattr(m, "check_smoke_test", lambda cfg: [])
    return m


def test_findings_still_exit_zero(mod, capsys):
    """Issues found => exit 0 (a report), not 1 (a failure)."""
    mod.check_config = lambda cfg: ["vision.model is not routable"]
    rc = mod.main()
    out = capsys.readouterr().out
    assert rc == 0, "a finding must not be reported as a failed run"
    assert "VISION HEALTH CHECK FAILED" in out, "the finding must still be printed"
    assert "vision.model is not routable" in out


def test_finding_is_persisted_to_state(mod, tmp_path):
    """The alarm path is the state file — it must still be written."""
    mod.check_config = lambda cfg: ["boom"]
    mod.main()
    assert (tmp_path / "vision_health.json").exists()
    assert "boom" in (tmp_path / "vision_health.json").read_text()


def test_healthy_is_silent_and_zero(mod, capsys):
    mod.check_config = lambda cfg: []
    rc = mod.main()
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_not_configured_is_zero(mod, monkeypatch):
    monkeypatch.setattr(mod, "load_vision_config", lambda: None)
    assert mod.main() == 0
