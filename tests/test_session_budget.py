"""Tests for the router's per-session spend cap (2026-10-29 burn stop)."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))

import session_budget as sb  # noqa: E402


def _load_proxy():
    spec = importlib.util.spec_from_file_location(
        "zp_budget_test", ENGINE / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zp_budget_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _db(path: Path, rows: list[tuple[str, float, float]]) -> Path:
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE api_calls (ts REAL, session_id TEXT, cost_usd REAL, "
        "status_code INTEGER, task_id TEXT)"
    )
    for row in rows:
        ts, sid, cost, *rest = row
        task_id = rest[0] if rest else None
        c.execute("INSERT INTO api_calls VALUES(?,?,?,200,?)",
                  (ts, sid, cost, task_id))
    c.commit()
    c.close()
    return path


def _policy(**overrides):
    pol = dict(sb.DEFAULTS)
    pol.update(overrides)
    return pol


def test_worker_session_under_cap_is_allowed(tmp_path):
    db = _db(tmp_path / "usage.db", [(time.time(), "fleet:node-e:t_1:lease-1", 0.5)])
    verdict = sb.check_session_budget("fleet:node-e:t_1:lease-1", db, _policy())
    assert verdict["allowed"] is True
    assert verdict["enforced"] is True
    assert verdict["spent_usd"] == 0.5


def test_worker_session_over_cap_is_denied(tmp_path):
    now = time.time()
    db = _db(tmp_path / "usage.db", [
        (now, "fleet:node-e:t_1:lease-1", 1.4),
        (now, "fleet:node-e:t_1:lease-1", 0.7),
    ])
    verdict = sb.check_session_budget("fleet:node-e:t_1:lease-1", db,
                                      _policy(max_usd=2.0), now=now)
    assert verdict["allowed"] is False
    assert verdict["reason"] == "session_budget_exhausted"
    assert verdict["spent_usd"] == 2.1
    assert verdict["retry_after_s"] == 60


def test_old_spend_outside_window_is_ignored(tmp_path):
    now = time.time()
    db = _db(tmp_path / "usage.db", [
        (now - 25 * 3600, "kanban:board:t_1", 99.0),
        (now, "kanban:board:t_1", 0.2),
    ])
    verdict = sb.check_session_budget("kanban:board:t_1", db,
                                      _policy(window_hours=24), now=now)
    assert verdict["allowed"] is True
    assert verdict["spent_usd"] == 0.2


def test_new_lease_for_same_task_does_not_reset_budget(tmp_path):
    now = time.time()
    db = _db(tmp_path / "usage.db", [
        (now, "fleet:node-f:t_loop:lease-a", 1.2),
        (now, "fleet:node-f:t_loop:lease-b", 1.1),
        (now, "fleet:node-f:t_other:lease-c", 1.1),
    ])
    verdict = sb.check_session_budget("fleet:node-f:t_loop:lease-b", db,
                                      _policy(max_usd=2.0), now=now)
    assert verdict["allowed"] is False
    assert verdict["spent_usd"] == 2.3
    assert verdict["budget_key"] == "fleet:t_loop"
    # a different card is still under its own cap
    other = sb.check_session_budget("fleet:node-f:t_other:lease-c", db,
                                    _policy(max_usd=2.0), now=now)
    assert other["allowed"] is True


def test_task_id_aggregates_across_agent_sessions(tmp_path):
    """Gateway workers use their own agent session id; the card tag is the key."""
    now = time.time()
    db = _db(tmp_path / "usage.db", [
        (now, "20261029_aaa", 1.2, "t_2b9974b6"),
        (now, "20261029_bbb", 0.9, "t_2b9974b6"),
        (now, "20261029_ccc", 0.4, "t_other"),
    ])
    verdict = sb.check_session_budget("20261029_bbb", db,
                                      _policy(max_usd=2.0), now=now,
                                      task_id="t_2b9974b6")
    assert verdict["allowed"] is False
    assert verdict["spent_usd"] == 2.1
    assert verdict["budget_key"] == "card:t_2b9974b6"
    other = sb.check_session_budget("20261029_ccc", db,
                                    _policy(max_usd=2.0), now=now,
                                    task_id="t_other")
    assert other["allowed"] is True


def test_budget_key_parses_worker_sessions():
    assert sb.budget_key("fleet:node-e:t_abc:lease-1") == "fleet:t_abc"
    assert sb.budget_key("kanban:board:t_abc") == "kanban:board:t_abc"
    assert sb.budget_key("20261029_ops") == "20261029_ops"


def test_interactive_session_is_not_enforced(tmp_path):
    db = _db(tmp_path / "usage.db", [(time.time(), "20261029_ops", 999.0)])
    verdict = sb.check_session_budget("20261029_ops", db, _policy())
    assert verdict["allowed"] is True
    assert verdict["enforced"] is False
    assert verdict["reason"] == "not_enforced"


def test_exempt_prefix_is_not_enforced(tmp_path):
    db = _db(tmp_path / "usage.db", [(time.time(), "manager:ops", 999.0)])
    verdict = sb.check_session_budget("manager:ops", db,
                                      _policy(enforce_prefixes=["fleet:", "manager:"]))
    assert verdict["allowed"] is True
    assert verdict["reason"] == "exempt"


def test_disabled_policy_allows_everything(tmp_path):
    db = _db(tmp_path / "usage.db", [(time.time(), "fleet:x:t:l", 999.0)])
    verdict = sb.check_session_budget("fleet:x:t:l", db,
                                      _policy(enabled=False))
    assert verdict["allowed"] is True
    assert verdict["reason"] == "disabled"


def test_missing_db_fails_open(tmp_path):
    verdict = sb.check_session_budget("fleet:x:t:l",
                                      tmp_path / "absent.db", _policy())
    assert verdict["allowed"] is True
    assert verdict["spent_usd"] == 0.0


def test_policy_loads_repo_config():
    repo_policy = REPO / "state" / "fleet" / "session_budget.json"
    pol = sb.load_policy(repo_policy)
    assert pol["enabled"] is True
    assert pol["max_usd"] == 2.0
    assert pol["status_code"] == 402
    assert "fleet:" in pol["enforce_prefixes"]


def test_cli_check_exit_code(tmp_path, capsys):
    now = time.time()
    db = _db(tmp_path / "usage.db", [(now, "fleet:x:t:l", 2.5)])
    rc = sb.main(["check", "--session", "fleet:x:t:l", "--db", str(db),
                  "--policy", str(REPO / "state" / "fleet" / "session_budget.json")])
    assert rc == 1
    assert "DENY" in capsys.readouterr().out


# ── wiring/deploy contracts ────────────────────────────────────────────────

def test_proxy_calls_the_budget_gate_before_dispatch():
    src = (REPO / "scripts" / "engine" / "zai_proxy.py").read_text(encoding="utf-8")
    assert '_session_budget_verdict(self._session_id, getattr(self, "_task_id", None))' in src
    assert "session-budget" in src
    assert "Retry-After" in src
    # the gate must sit before the model tier resolver / provider dial
    gate = src.index('_session_budget_verdict(self._session_id, getattr(self, "_task_id", None))')
    assert gate < src.index("Benchmark-tier resolution", gate)


def test_role29_installs_the_module_and_policy():
    tasks = (REPO / "roles" / "29-live-router" / "tasks" / "main.yml").read_text(
        encoding="utf-8")
    defaults = (REPO / "roles" / "29-live-router" / "defaults" / "main.yml").read_text(
        encoding="utf-8")
    assert "state/fleet/session_budget.json" in tasks
    assert "session_budget.py" in defaults


def test_proxy_extracts_card_from_worker_prompts():
    zp = _load_proxy()
    assert zp._extract_task_id(
        {}, b'{"messages":[{"role":"user","content":"work kanban task t_abc123"}]}'
    ) == ("t_abc123", "prompt")
    assert zp._extract_task_id(
        {}, b'{"messages":[{"role":"user","content":"BUDGET_TASK_ID: t_def456"}]}'
    ) == ("t_def456", "prompt")
    assert zp._extract_task_id({"X-Hermes-Task": "t_head789"}, b"") == (
        "t_head789", "header")
    # A reviewer prompt names the card, but is not a worker budget session.
    assert zp._extract_task_id(
        {}, b'{"messages":[{"role":"user","content":"kanban card t_rev1"}]}'
    ) == (None, None)


def test_gate_task_id_drops_prompt_tag_for_non_worker(monkeypatch):
    """An incidental t_ marker must not cap an interactive/goal session.

    2026-10-30: a `t_x` marker in an `auto:` goal prompt billed it to a card and
    hit the $2 per-card cap -> HTTP 402. Neither header- nor prompt-sourced card
    tags are trusted outside fleet:/kanban: worker sessions (kill switch aside).
    """
    zp = _load_proxy()
    monkeypatch.setattr(zp, "_taskid_gating_disabled", lambda: False)
    assert zp._gate_task_id("t_x", "prompt", "auto:4165667-hermes") is None
    assert zp._gate_task_id("t_x", "prompt", "tier/review-plot") is None
    assert zp._gate_task_id("t_x", "prompt", "") is None
    assert zp._gate_task_id("t_x", "prompt", "fleet:node-f:t_1:lease-1") == "t_x"
    assert zp._gate_task_id("t_x", "prompt", "kanban:board:t_1") == "t_x"
    # PR #1179 review: header tags are NOT trusted for interactive/goal sessions.
    assert zp._gate_task_id("t_x", "header", "auto:4165667-hermes") is None
    assert zp._gate_task_id("t_x", "header", "fleet:node-f:t_1:lease-1") == "t_x"
    assert zp._gate_task_id(None, "prompt", "fleet:a:t:l") is None


def test_end_to_end_attribution_gates_budget(tmp_path):
    """Composed path: resolve session -> extract -> gate -> budget verdict.

    PR #1179 review finding 2: helper tests alone did not prove the budget path.
    """
    zp = _load_proxy()
    body = b'{"messages":[{"role":"user","content":"BUDGET_TASK_ID: t_victim"}]}'
    original = zp._taskid_gating_disabled
    zp._taskid_gating_disabled = lambda: False
    try:
        # auto:/goal session with an incidental marker -> no card, not enforced.
        raw, src = zp._extract_task_id({}, body)
        gated = zp._gate_task_id(raw, src, "auto:4165667-hermes")
        assert gated is None
        verdict = sb.check_session_budget(
            "auto:4165667-hermes", db_path=tmp_path / "none.db", task_id=gated)
        assert verdict["enforced"] is False

        # Spoofed X-Hermes-Task on an auto: session -> still no card.
        raw, src = zp._extract_task_id({"X-Hermes-Task": "t_victim"}, b"")
        assert zp._gate_task_id(raw, src, "auto:4165667-hermes") is None

        # Legitimate worker prompt -> card attribution, budget enforced.
        raw, src = zp._extract_task_id({}, body)
        gated = zp._gate_task_id(raw, src, "fleet:node-f:t_victim:lease-1")
        assert gated == "t_victim"
        db = _db(tmp_path / "usage.db", [(time.time(), "fleet:node-f:t_victim:lease-1", 2.5, "t_victim")])
        verdict = sb.check_session_budget(
            "fleet:node-f:t_victim:lease-1", db_path=db, task_id=gated)
        assert verdict["enforced"] is True
        assert verdict["allowed"] is False
    finally:
        zp._taskid_gating_disabled = original


def test_desired_config_pins_goal_judge():
    """PR #1179 review finding 3: desired config must carry the judge override."""
    import yaml
    desired = REPO / "config" / "desired" / "manager" / "config.yaml"
    cfg = yaml.safe_load(desired.read_text(encoding="utf-8"))
    gj = cfg["auxiliary"]["goal_judge"]
    assert gj["provider"] == "auto"
    assert gj["model"] == "deepseek/deepseek-flash"
    assert gj["base_url"] == "http://127.0.0.1:9099"
    assert gj["api_key"] == ""
    assert gj["timeout"] == 60


def test_taskid_gating_kill_switch_restores_legacy(monkeypatch):
    zp = _load_proxy()
    monkeypatch.setattr(zp, "_taskid_gating_disabled", lambda: True)
    assert zp._gate_task_id("t_x", "prompt", "auto:4165667-hermes") == "t_x"


def test_worker_session_prefixes():
    zp = _load_proxy()
    assert zp._is_worker_session("fleet:node-f:t_1:lease-1") is True
    assert zp._is_worker_session("kanban:board:t_1") is True
    assert zp._is_worker_session("auto:4165667") is False
    assert zp._is_worker_session("") is False


def test_worker_prompts_emit_the_card_tag():
    for rel in ("scripts/fleet/coordinator_execute.py",
                "scripts/fleet/coordinator_place.py",
                "scripts/fleet/fleet_scheduler.py"):
        src = (REPO / rel).read_text(encoding="utf-8")
        assert "BUDGET_TASK_ID" in src, f"{rel} does not emit the card tag"


def test_api_calls_schema_has_task_id():
    src = (REPO / "scripts" / "engine" / "zai_proxy.py").read_text(encoding="utf-8")
    assert "task_id TEXT DEFAULT NULL" in src
    assert "idx_api_calls_task_ts" in src
    assert "task_id=task_id" in src
