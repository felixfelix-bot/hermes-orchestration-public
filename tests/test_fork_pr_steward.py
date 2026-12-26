"""fork_pr_steward: stable per-PR idempotency key stops duplicate cards."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "state" / "manager" / "scripts"))
import fork_pr_steward as fps  # noqa: E402


def test_stewardship_key_is_stable_and_per_pr():
    assert fps.stewardship_key("o/r", 1331) == fps.stewardship_key("o/r", 1331)
    assert fps.stewardship_key("o/r", 1331) != fps.stewardship_key("o/r", 1332)
    assert fps.stewardship_key("o/r", 1331) == "fork-pr-steward:o/r#1331"


def test_kanban_passes_idempotency_key(monkeypatch):
    seen = {}

    class R:
        returncode = 0
        stdout = "t_abc created"
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return R()

    monkeypatch.setattr(fps.subprocess, "run", fake_run)
    ok, _note = fps.kanban("T", "B", fps.stewardship_key("o/r", 7))
    assert ok
    cmd = seen["cmd"]
    assert "--idempotency-key" in cmd
    assert cmd[cmd.index("--idempotency-key") + 1] == "fork-pr-steward:o/r#7"
