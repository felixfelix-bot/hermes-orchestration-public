"""incident_detector: create_kanban_task carries a per-class idempotency key."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "state" / "manager" / "scripts"))
import incident_detector as inc  # noqa: E402


def test_create_kanban_task_passes_idempotency_key(monkeypatch):
    seen = {}

    class R:
        returncode = 0
        stdout = '{"id": "t_abc12345"}'
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return R()

    monkeypatch.setattr(inc.subprocess, "run", fake_run)
    # kanban_db=None skips the (unrelated) model-override DB write.
    task_id, err = inc.create_kanban_task(
        "router-maintenance", "[INCIDENT] token_burn_spike", "body",
        "some/model", None, idempotency_key="incident-token_burn_spike")
    cmd = seen["cmd"]
    assert "--idempotency-key" in cmd
    assert cmd[cmd.index("--idempotency-key") + 1] == "incident-token_burn_spike"
    assert task_id == "t_abc12345"
