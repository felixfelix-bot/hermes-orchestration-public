"""Test: zai_monitor must never fabricate a bearer credential (PR #843 review).

Cold-review finding (gpt-6-astra, 2026-10-14): when ZAI_FALLBACK_API_KEY was
unset, the monitor sent the literal placeholder string
"${ZAI_API_KEY:-***ZAI_FRIEND_ROTATED***}" as the Authorization bearer — a
fabricated credential that also produced misleading fallback-quota rows. The
fallback poll must be SKIPPED when no real key is configured.

Both tests sandbox STATE_PATH so a run never clobbers the operator's real
~/.hermes/bot/zai_state.json (the unsandboxed first draft did exactly that).
"""
import importlib.util
import os
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "state" / "manager" / "scripts" / "zai_monitor.py"
SANDBOX = Path(os.environ.get("ZAI_TEST_STATE", "/tmp/zai_state_test.json"))


def _load_module():
    spec = importlib.util.spec_from_file_location("zai_monitor_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_no_placeholder_bearer_literal_in_source():
    src = SCRIPT.read_text()
    assert "ZAI_FRIEND_ROTATED" not in src, (
        "zai_monitor.py still carries the rotated-out placeholder credential "
        "literal (cold-review finding, PR #843)"
    )
    # The env read must have NO default that could become a credential.
    assert 'os.environ.get("ZAI_FALLBACK_API_KEY")' in src, (
        "ZAI_FALLBACK_API_KEY must be read with no default; the fallback poll "
        "is skipped when it is unset"
    )


def test_fallback_poll_skipped_when_key_unset():
    mod = _load_module()
    calls = []

    def fake_fetch(key):
        calls.append(key)
        return {"data": {"limits": [{"type": "TOKENS_LIMIT", "percentage": 95}]}}

    env = {k: v for k, v in os.environ.items() if k != "ZAI_FALLBACK_API_KEY"}
    with mock.patch.object(mod, "fetch_quota", fake_fetch), \
         mock.patch.object(mod, "load_key", lambda: None), \
         mock.patch.object(mod, "STATE_PATH", SANDBOX), \
         mock.patch.dict(os.environ, env, clear=True):
        rc = mod.main()

    assert rc in (0, 1)
    # With NO keys configured there must be ZERO quota polls — in particular
    # no call carrying a fabricated placeholder credential.
    assert calls == [], (
        f"unexpected quota polls with no keys configured: {calls}"
    )
    state =SANDBOX.read_text()
    assert '"no_api_key"' in state, "expected the no_api_key state record"
    SANDBOX.unlink()


def test_fallback_poll_uses_real_key_when_set():
    """When a real fallback key IS configured, the fallback poll fires with it."""
    mod = _load_module()
    calls = []

    def fake_fetch(key):
        calls.append(key)
        if key == "primary-key":
            return {"data": {"limits": [{"type": "TOKENS_LIMIT", "percentage": 10}]}}
        return {"data": {"limits": [{"type": "TOKENS_LIMIT", "percentage": 50}]}}

    with mock.patch.object(mod, "fetch_quota", fake_fetch), \
         mock.patch.object(mod, "load_key", lambda: "primary-key"), \
         mock.patch.object(mod, "STATE_PATH", SANDBOX), \
         mock.patch.dict(os.environ, {"ZAI_FALLBACK_API_KEY": "real-fallback"}, clear=True):
        rc = mod.main()

    assert rc in (0, 1)
    assert calls == ["primary-key", "real-fallback"], (
        f"expected primary + real fallback polls, got {calls}"
    )
    SANDBOX.unlink()
