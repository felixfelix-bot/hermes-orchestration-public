#!/usr/bin/env python3
"""Tests for Fleet auto (tier/auto) inline triage."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts" / "fleet",
          ROOT / "scripts" / "engine" / "src",
          ROOT / "scripts" / "engine"):
    sp = str(p)
    if sp in sys.path:
        sys.path.remove(sp)
    sys.path.insert(0, sp)

# Import repo flat_router before kev_model_policy (which inserts ~/.hermes/bot
# onto sys.path) so tests never bind to a stale live router module.
import flat_router as fr_repo  # noqa: E402,F401
for p in (ROOT / "scripts" / "fleet",
          ROOT / "scripts" / "engine" / "src",
          ROOT / "scripts" / "engine"):
    sp = str(p)
    if sp in sys.path:
        sys.path.remove(sp)
    sys.path.insert(0, sp)

import auto_triage as at  # noqa: E402
import kev_backends as kb  # noqa: E402
import kev_model_policy as kp  # noqa: E402
import quality_bands as qb  # noqa: E402
import task_capabilities as tc  # noqa: E402
import context_profiles as cp  # noqa: E402


def _cand(model="deepseek/deepseek-v4.1-flash-1214", cost=0.05, score=20.0,
          provider="deepseek", band="standard", tier_order=0):
    return {
        "model": model, "provider": provider, "cost_per_m": cost,
        "score": score, "band": band, "tier_order": tier_order,
        "tool_use": "strong", "coding": "pro", "context_window": 1048576,
    }


def _cfg(**over):
    cfg = {
        "mode": "ambiguous",
        "secondary": "ollama_cloud",
        "fallback_order": [],
        "ambiguous_threshold": 0.10,
        "premium_always_llm": True,
        "cache_ttl_hours": 24,
        "prompt_version": "test-auto-v1",
        "no_cache": False,
        "selection": {
            "dominance_cost_tolerance": 0.05,
            "standard_upgrade_max_premium": 0.25,
            "standard_quality_gap": 0.10,
        },
    }
    cfg.update(over)
    return cfg


class FakeFR:
    def __init__(self, deliverable=None, ttl_hours=24, max_sessions=100):
        self.deliverable = deliverable if deliverable is not None else {}
        self.ttl_hours = ttl_hours
        self.max_sessions = max_sessions
        self.calls = []

    def _tier_registry(self):
        return ({"stickiness_ttl_hours": self.ttl_hours,
                 "stickiness_max_sessions": self.max_sessions}, {})

    def select_provider(self, model, **kwargs):
        self.calls.append(model)
        if model in self.deliverable:
            return [types.SimpleNamespace(
                name=self.deliverable[model], model=model,
                effective_cost=0.1)]
        return []


@pytest.fixture(autouse=True)
def wired(monkeypatch, tmp_path):
    at.reset_sticky()
    fake_fr = FakeFR()
    monkeypatch.setattr(at, "BOT_DIR", str(tmp_path / "bot"))
    monkeypatch.setattr(at, "kp", kp)
    monkeypatch.setattr(at, "kb", kb)
    monkeypatch.setattr(at, "tc", tc)
    monkeypatch.setattr(at, "qb", qb)
    monkeypatch.setattr(at, "cp", cp)
    monkeypatch.setattr(at, "fr", fake_fr)
    monkeypatch.setattr(kp, "_state", lambda row, tier, cands, band: {
        "task": {"class": row.get("task_class")},
        "tier": tier, "band": (band or {}).get("band"),
        "eligible": [c.get("model") for c in cands]})
    monkeypatch.setattr(kp, "_model_questions", lambda cands: {
        "best_model": {"type": "choice",
                       "criteria": {c.get("model"): "" for c in cands}}})
    monkeypatch.setattr(kp, "DECISION_CACHE", tmp_path / "kev_decision_cache.jsonl")
    kp._DECISION_CACHE = None
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return fake_fr


# ── context / session extraction ────────────────────────────────────────────
def test_session_key_prefers_explicit_header():
    body = {"messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]}
    ctx = at.extract_context(body, {"X-Hermes-Session": "sess-123"})
    assert ctx["session_key"] == "sess-123"
    assert ctx["session_source"] == "header"
    assert ctx["task_text"] == "hello"


def test_session_key_falls_back_to_system_plus_first_user_hash():
    one = {"messages": [
        {"role": "system", "content": "You are OpenCode."},
        {"role": "user", "content": "Fix the parser bug"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "now add a test"},
    ]}
    two = {"messages": [
        {"role": "system", "content": "You are OpenCode."},
        {"role": "user", "content": "Fix the parser bug"},
        {"role": "user", "content": "a totally different follow-up"},
    ]}
    c1 = at.extract_context(one)
    c2 = at.extract_context(two)
    assert c1["session_source"] == "conversation_hash"
    assert c1["session_key"].startswith("auto:conv-")
    assert c1["session_key"] == c2["session_key"]
    # latest user message is the task text, not the first
    assert c1["task_text"] == "now add a test"
    assert c2["task_text"] == "a totally different follow-up"
    # different first user message -> different conversation
    other = at.extract_context({"messages": [
        {"role": "system", "content": "You are OpenCode."},
        {"role": "user", "content": "A different task"},
    ]})
    assert other["session_key"] != c1["session_key"]


def test_meshrelay_attribution_header_falls_back_to_conversation_hash():
    """A relay-attribution header must not collapse every peer conversation."""
    hdr = {"X-Hermes-Session": "meshrelay:fd00:db8::1"}
    one = at.extract_context({"messages": [
        {"role": "system", "content": "You are OpenCode."},
        {"role": "user", "content": "Fix the parser bug"},
    ]}, hdr)
    two = at.extract_context({"messages": [
        {"role": "system", "content": "You are OpenCode."},
        {"role": "user", "content": "Write the documentation guide"},
    ]}, hdr)
    assert one["session_source"] == "conversation_hash"
    assert one["session_key"].startswith("auto:conv-")
    assert two["session_source"] == "conversation_hash"
    assert one["session_key"] != two["session_key"]
    # task_text fast path applies the same rule
    req = at.triage_request(task_text="Fix the parser bug", headers=hdr)
    assert req["session_source"] == "conversation_hash"
    assert req["session_key"].startswith("auto:conv-")


def test_task_text_trims_to_2000_chars_and_handles_content_parts():
    long = "x" * 5000
    ctx = at.extract_context({"messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "prefix "},
            {"type": "image_url", "image_url": {"url": "data:..."}},
            {"type": "text", "text": long},
        ]},
    ]})
    assert len(ctx["task_text"]) == at.TASK_TEXT_MAX_CHARS
    assert ctx["task_chars"] == at.TASK_TEXT_MAX_CHARS
    assert ctx["task_hash"]
    assert ctx["session_key"].startswith("auto:conv-")


def test_extract_context_never_raises_on_malformed_body():
    for bad in (b"not json", "{", None, [], {"messages": "nope"}):
        ctx = at.extract_context(bad)
        assert ctx["session_key"]
        assert ctx["task_hash"]


# ── classification -> tier -> band ──────────────────────────────────────────
@pytest.mark.parametrize("prompt,expected_class,expected_tier", [
    ("Fix the bug and implement the feature", "coding", "tier/coding-worker"),
    ("Rename the old helper function", "mechanical", "tier/coding-worker"),
    ("Review this pull request for bugs", "code_review", "tier/consultant"),
    ("Prove the theorem with an equation", "math", "tier/consultant"),
    ("Analyze this CSV dataset with pandas", "data", "tier/consultant"),
    ("Research and compare database options", "research", "tier/consultant"),
    ("Write the documentation guide", "docs", "tier/fleet-3"),
    ("Plot the figure and chart", "plotting", "tier/visual-consultant"),
    ("Review this KiCad PCB schematic", "schematic_review",
     "tier/schematic-review"),
    ("Say hello to the user", "general", "tier/fleet-3"),
])
def test_classify_then_choose_tier(monkeypatch, prompt, expected_class,
                                   expected_tier):
    seen = {}

    def fake_build(tier, priority, task_class, **kw):
        seen.update({"tier": tier, "priority": priority,
                     "task_class": task_class, **kw})
        band = qb.select_band(task_class, priority, kw.get("urgency"),
                              kw.get("risk"), bool(kw.get("review_required")))
        return [_cand(band=band)], {"band": band, "requested_band": band,
                                    "source": "band"}

    monkeypatch.setattr(kp, "build_band_candidates", fake_build)
    out = at.triage_task(prompt, cfg=_cfg())
    assert out["task_class"] == expected_class
    assert out["tier"] == expected_tier
    assert seen["tier"] == expected_tier
    assert seen["task_class"] == expected_class
    # default priority=2 must reach quality_bands as STANDARD (operator scale)
    assert out["priority"] == 2
    assert seen["priority"] == 2
    assert seen["urgency"] == "normal"
    # risk/review come from the deterministic classifier (so code_review
    # selects the premium review band, coding standard, etc.).
    cls = tc.classify_task(prompt.splitlines()[0][:200], prompt)
    expected_band = qb.select_band(expected_class, 2, "normal",
                                   cls["risk"], cls["review_required"])
    assert out["band"] == expected_band
    assert out["decision_source"] == "deterministic_single"
    assert out["ok"] is True
    assert out["kev_attempted"] is False


def test_priority_and_risk_can_escalate_band(monkeypatch):
    def fake_build(tier, priority, task_class, **kw):
        band = qb.select_band(task_class, priority, kw.get("urgency"),
                              kw.get("risk"), bool(kw.get("review_required")))
        return [_cand(band=band)], {"band": band, "requested_band": band,
                                    "source": "band"}

    monkeypatch.setattr(kp, "build_band_candidates", fake_build)
    urgent = at.triage_task("Fix the bug", priority=4, cfg=_cfg())
    assert urgent["band"] == "premium"
    risky = at.triage_task("Write documentation", priority=2,
                           risk="security", cfg=_cfg())
    assert risky["band"] == "premium"


# ── deterministic-first / Kev escalation / cache / fallback ─────────────────
def _ambiguous_candidates():
    return [_cand("model/a", cost=0.05, score=20.0),
            _cand("model/b", cost=0.06, score=20.0)]


def test_deterministic_clear_gap_does_not_call_kev(monkeypatch):
    calls = []
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: ([
                            _cand("cheap/one", cost=0.01, score=1.0),
                            _cand("strong/two", cost=0.10, score=10.0),
                        ], {"band": "standard", "requested_band": "standard",
                            "source": "band"}))
    out = at.triage_task("Fix the bug", cfg=_cfg(),
                         decide_fn=lambda *a: calls.append(1))
    assert calls == []
    assert out["decision_source"] == "deterministic_standard"
    assert out["kev_attempted"] is False
    assert out["chosen_model"] == "cheap/one"


def test_ambiguous_calls_kev_and_uses_valid_choice(monkeypatch):
    calls = []

    def decide(state, questions):
        calls.append(state)
        return {"model": "test-kev",
                "answers": {"best_model": {"type": "choice",
                                           "choice": "model/b"}},
                "_source": "ollama_cloud"}

    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (_ambiguous_candidates(),
                                         {"band": "standard",
                                          "requested_band": "standard",
                                          "source": "band"}))
    out = at.triage_task("Fix the bug", cfg=_cfg(), decide_fn=decide)
    assert len(calls) == 1
    assert out["decision_source"] == "kev"
    assert out["kev_used"] is True
    assert out["kev_attempted"] is True
    assert out["kev_backend"] == "ollama_cloud"
    assert out["chosen_model"] == "model/b"
    assert out["fallback"] is False


def test_kev_decision_cache_reused_without_second_call(monkeypatch):
    calls = []

    def decide(state, questions):
        calls.append(1)
        return {"model": "test-kev",
                "answers": {"best_model": {"type": "choice",
                                           "choice": "model/b"}},
                "_source": "deepseek"}

    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (_ambiguous_candidates(),
                                         {"band": "standard",
                                          "requested_band": "standard",
                                          "source": "band"}))
    first = at.triage_task("Fix the bug", cfg=_cfg(), decide_fn=decide)
    assert first["decision_source"] == "kev" and len(calls) == 1
    second = at.triage_task("Fix the bug", cfg=_cfg(), decide_fn=decide)
    assert len(calls) == 1
    assert second["decision_source"] == "cache"
    assert second["cache_hit"] is True
    assert second["chosen_model"] == "model/b"


@pytest.mark.parametrize("bad_choice,reason", [
    ("outside/eligible", "kev_choice_out_of_band"),
    ("", "kev_no_choice"),
])
def test_invalid_kev_choice_falls_back_deterministically(monkeypatch,
                                                         bad_choice, reason):
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (_ambiguous_candidates(),
                                         {"band": "standard",
                                          "requested_band": "standard",
                                          "source": "band"}))
    out = at.triage_task(
        "Fix the bug", cfg=_cfg(),
        decide_fn=lambda s, q: {
            "answers": {"best_model": {"choice": bad_choice}},
            "_source": "deepseek"})
    assert out["decision_source"] == "fallback"
    assert out["fallback_reason"] == reason
    assert out["chosen_model"] in out["eligible"]
    assert out["fallback"] is True


def test_kev_timeout_fails_open_to_deterministic(monkeypatch):
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (_ambiguous_candidates(),
                                         {"band": "standard",
                                          "requested_band": "standard",
                                          "source": "band"}))

    def slow(state, questions):
        time.sleep(0.4)
        return {"answers": {"best_model": {"choice": "model/b"}}}

    started = time.time()
    out = at.triage_task("Fix the bug", cfg=_cfg(no_cache=True),
                         decide_fn=slow, timeout_s=0.05)
    elapsed = time.time() - started
    assert elapsed < 0.3, f"timeout was not enforced: {elapsed:.2f}s"
    assert out["decision_source"] == "fallback"
    assert out["fallback_reason"] == "kev_timeout"
    assert out["chosen_model"] in out["eligible"]
    assert out["kev_attempted"] is True
    assert out["kev_used"] is False


def test_llm_disabled_uses_deterministic_even_if_ambiguous(monkeypatch):
    calls = []
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (_ambiguous_candidates(),
                                         {"band": "standard",
                                          "requested_band": "standard",
                                          "source": "band"}))
    out = at.triage_task("Fix the bug", cfg=_cfg(), allow_llm=False,
                         decide_fn=lambda *a: calls.append(1))
    assert calls == []
    assert out["decision_source"] == "deterministic_standard"
    assert out["kev_attempted"] is False


def test_no_candidates_reports_fallback(monkeypatch):
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: ([], {"band": "standard",
                                              "requested_band": "standard",
                                              "source": "no_eligible_model"}))
    out = at.triage_task("Fix the bug", cfg=_cfg())
    assert out["ok"] is False
    assert out["fallback"] is True
    assert out["fallback_reason"] == "no_eligible_candidates"
    assert out["decision_source"] == "fallback"


# ── real band candidate builder + dominance through auto triage ────────────
def test_auto_triage_uses_real_band_builder_dominance(monkeypatch):
    m1214 = "deepseek/deepseek-v4.1-flash-1214"
    m1017 = "deepseek/deepseek-v4.1-flash-1017"
    costs = {m1214: 0.05, m1017: 0.05}

    class FakeQB:
        @staticmethod
        def resolve_candidates(*a, **k):
            return {"band": "standard", "requested_band": "standard",
                    "source": "band", "ceiling": None, "tier_order_first": False,
                    "details": [
                        {"model": m1214, "score": 20.0, "floor": {},
                         "assumed_axes": [], "relaxed_axes": [],
                         "tier_order": 0},
                        {"model": m1017, "score": 20.0, "floor": {},
                         "assumed_axes": [], "relaxed_axes": [],
                         "tier_order": 1},
                    ]}

    monkeypatch.setattr(kp, "QUALITY_BANDS_ENABLED", True)
    monkeypatch.setattr(kp, "qb", FakeQB)
    monkeypatch.setattr(kp, "_tiers", lambda: {"tier/coding-worker": {}})
    monkeypatch.setattr(kp, "_bench", lambda: {
        m1214: {"supersedes": [m1017]}, m1017: {}})
    monkeypatch.setattr(kp, "_history", lambda: {})

    def fake_price(model, entry, tier, priority, task_class, spatial):
        if model not in costs:
            return None
        return _cand(model, cost=costs[model], score=20.0)

    monkeypatch.setattr(kp, "_candidate_price", fake_price)
    out = at.triage_task("Fix the bug", cfg=_cfg())
    assert out["eligible"] == [m1214]
    assert out["chosen_model"] == m1214

    # 1214 outside dominance tolerance -> both remain; price ties -> 1214 first.
    costs[m1214] = 0.20
    out = at.triage_task("Fix the bug", cfg=_cfg())
    assert set(out["eligible"]) == {m1214, m1017}
    assert out["chosen_model"] == m1017  # standard picks cheapest

    # 1214 undeliverable -> absent from priced set -> 1017 remains eligible.
    costs[m1214] = 0.05
    monkeypatch.setattr(kp, "_candidate_price",
                        lambda model, *a: (_cand(model, cost=0.05, score=20.0)
                                           if model == m1017 else None))
    out = at.triage_task("Fix the bug", cfg=_cfg())
    assert out["eligible"] == [m1017]
    assert out["chosen_model"] == m1017


# ── conversation stickiness / hysteresis ────────────────────────────────────
def test_sticky_model_kept_across_followup_turns(monkeypatch, wired):
    wired.deliverable = {"model/a": "deepseek", "model/b": "openrouter"}
    calls = []

    def fake_build(*a, **k):
        calls.append(1)
        model = "model/a" if len(calls) == 1 else "model/b"
        return [_cand(model)], {"band": "standard",
                                "requested_band": "standard", "source": "band"}

    monkeypatch.setattr(kp, "build_band_candidates", fake_build)
    msg1 = [{"role": "system", "content": "sys"},
            {"role": "user", "content": "Fix the parser bug"}]
    msg2 = msg1 + [{"role": "assistant", "content": "done"},
                   {"role": "user", "content": "Now add a regression test"}]
    now = 1_000_000.0
    first = at.triage_request(messages=msg1, cfg=_cfg(), now=now)
    assert first["chosen_model"] == "model/a"
    assert first["sticky"] is False
    second = at.triage_request(messages=msg2, cfg=_cfg(), now=now + 60)
    assert second["chosen_model"] == "model/a"
    assert second["decision_source"] == "sticky"
    assert second["original_source"] == "deterministic_single"
    assert second["sticky"] is True
    assert second["ts"] > first["ts"]  # sticky log row gets its own timestamp
    assert len(calls) == 1  # no re-triage on the follow-up, including tool loop
    assert wired.calls  # incumbent was re-validated for deliverability


def test_sticky_retries_after_ttl(monkeypatch, wired):
    wired.ttl_hours = 1.0
    wired.deliverable = {"model/a": "deepseek", "model/b": "openrouter"}
    seq = iter([[_cand("model/a")], [_cand("model/b")]])
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (next(seq), {
                            "band": "standard", "requested_band": "standard",
                            "source": "band"}))
    msg = [{"role": "user", "content": "Fix the bug"}]
    now = 2_000_000.0
    a = at.triage_request(messages=msg, cfg=_cfg(), now=now)
    assert a["chosen_model"] == "model/a"
    # TTL expired -> re-triage picks the new winner.
    b = at.triage_request(messages=msg, cfg=_cfg(), now=now + 4000)
    assert b["chosen_model"] == "model/b"
    assert b["decision_source"] != "sticky"


def test_sticky_re_resolves_when_incumbent_undeliverable(monkeypatch,
                                                         wired):
    wired.deliverable = {"model/a": "deepseek"}
    seq = iter([[_cand("model/a")], [_cand("model/b")]])
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (next(seq), {
                            "band": "standard", "requested_band": "standard",
                            "source": "band"}))
    msg = [{"role": "user", "content": "Fix the bug"}]
    now = 3_000_000.0
    assert at.triage_request(messages=msg, cfg=_cfg(),
                             now=now)["chosen_model"] == "model/a"
    # model/a loses all deliverable lanes -> re-triage inside the TTL.
    wired.deliverable = {"model/b": "openrouter"}
    b = at.triage_request(messages=msg, cfg=_cfg(), now=now + 10)
    assert b["chosen_model"] == "model/b"
    assert b["decision_source"] != "sticky"
    d = at.triage_request(messages=msg, cfg=_cfg(), now=now + 20)
    assert d["chosen_model"] == "model/b"
    assert d["decision_source"] == "sticky"


def test_explicit_session_header_is_sticky_across_different_messages(
        monkeypatch, wired):
    wired.deliverable = {"model/a": "deepseek"}
    calls = []
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: (calls.append(1) or [_cand("model/a")],
                                         {"band": "standard",
                                          "requested_band": "standard",
                                          "source": "band"}))
    hdr = {"X-Hermes-Session": "oc-chat-42"}
    first = at.triage_request(
        messages=[{"role": "user", "content": "Fix bug one"}],
        headers=hdr, cfg=_cfg(), now=100.0)
    second = at.triage_request(
        messages=[{"role": "user", "content": "Different question"}],
        headers=hdr, cfg=_cfg(), now=110.0)
    assert first["session_source"] == "header"
    assert first["session_key"] == "oc-chat-42"
    assert second["decision_source"] == "sticky"
    assert second["chosen_model"] == "model/a"
    assert len(calls) == 1


# ── kill switch ─────────────────────────────────────────────────────────────
def test_killswitch_falls_back_to_manager_min(tmp_path):
    bot = tmp_path / "bot"
    bot.mkdir(exist_ok=True)
    (bot / ".disable_auto_tier").write_text("1")
    assert at.auto_killswitch_active(bot) is True
    out = at.triage_request(
        messages=[{"role": "user", "content": "Fix the bug"}],
        bot_dir=bot)
    assert out["killswitch"] is True
    assert out["ok"] is False
    assert out["tier"] == "tier/fleet-3"
    assert out["decision_source"] == "killswitch"
    assert out["fallback_reason"] == "auto_tier_disabled"


# ── logging / headers / privacy ─────────────────────────────────────────────
def test_log_auto_triage_row_and_headers(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: ([_cand("model/a")], {
                            "band": "standard", "requested_band": "standard",
                            "source": "band"}))
    raw = "Fix the bug in my secret token=abc123"
    out = at.triage_request(
        messages=[{"role": "user", "content": raw}],
        cfg=_cfg(), bot_dir=tmp_path / "bot")
    assert "task_text" not in out  # privacy: never expose raw text in decision
    db = tmp_path / "zai_usage.db"
    assert at.log_auto_triage(out, db_path=db) is True
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    row = dict(con.execute("SELECT * FROM auto_triage").fetchone())
    con.close()
    assert row["task_class"] == "coding"
    assert row["tier"] == "tier/coding-worker"
    assert row["band"] == "standard"
    assert row["chosen_model"] == "model/a"
    assert row["decision_source"] == "deterministic_single"
    assert row["sticky"] == 0
    assert row["task_hash"] == out["task_hash"]
    assert "secret" not in json.dumps(row) and "abc123" not in json.dumps(row)

    headers = dict(at.decision_headers(out))
    assert headers["X-Hermes-Triage-Tier"] == "tier/coding-worker"
    assert headers["X-Hermes-Triage-Band"] == "standard"
    assert headers["X-Hermes-Triage-Model"] == "model/a"
    assert headers["X-Hermes-Triage-Source"] == "deterministic_single"
    assert headers["X-Hermes-Triage-Fallback"] == "none"
    # no newline injection in header values
    risky = {"tier": "tier/x\r\nEvil: 1", "band": "standard",
             "chosen_model": "m\nX: y", "decision_source": "kev",
             "fallback_reason": "bad\nheader"}
    for _k, v in at.decision_headers(risky):
        assert "\r" not in v and "\n" not in v


def test_fallback_decision_headers_mark_reason(monkeypatch):
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: ([], {"band": "standard",
                                              "requested_band": "standard",
                                              "source": "no_eligible_model"}))
    out = at.triage_task("Fix the bug", cfg=_cfg())
    headers = dict(at.decision_headers(out, served_model="tier/fleet-3"))
    assert headers["X-Hermes-Triage-Model"] == "tier/fleet-3"
    assert headers["X-Hermes-Triage-Source"] == "fallback"
    assert headers["X-Hermes-Triage-Fallback"] == "no_eligible_candidates"


# ── proxy integration helpers ───────────────────────────────────────────────
def _load_proxy():
    engine = ROOT / "scripts" / "engine"
    if str(engine) not in sys.path:
        sys.path.insert(0, str(engine))
    spec = importlib.util.spec_from_file_location(
        "zai_proxy_auto_test", engine / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_proxy_detects_tier_auto_and_emits_headers(monkeypatch, tmp_path):
    zp = _load_proxy()
    assert zp._is_auto_tier_model("tier/auto") is True
    assert zp._is_auto_tier_model("tier/auto-1m") is True
    assert zp._auto_tier_profile("tier/auto-1m") == "tier/auto-1m"
    assert zp._is_auto_tier_model("tier/fleet-3") is False
    assert zp._is_auto_tier_model(None) is False
    # wrapper fallback when the module is unavailable
    decision = {"ok": False, "tier": "tier/fleet-3",
                "chosen_model": None, "decision_source": "fallback",
                "fallback_reason": "auto_triage_module_error"}
    hdrs = dict(zp._auto_triage_headers(decision))
    assert hdrs["X-Hermes-Triage-Tier"] == "tier/fleet-3"
    assert hdrs["X-Hermes-Triage-Source"] == "fallback"
    assert hdrs["X-Hermes-Triage-Fallback"] == "auto_triage_module_error"

    # central end_headers emits triage headers once (streaming + non-streaming)
    sent = []
    handler = object.__new__(zp.Handler)
    monkeypatch.setattr(handler, "send_header",
                        lambda k, v, *a, **kw: sent.append((k, v)),
                        raising=False)
    handler._triage_headers = [("X-Hermes-Triage-Tier", "tier/coding-worker")]
    handler._subst_from = None
    handler._subst_to = None
    handler._served_for_headers = None
    handler._original_for_headers = None
    monkeypatch.setattr(zp.BaseHTTPRequestHandler, "end_headers",
                        lambda self: None)
    zp.Handler.end_headers(handler)
    assert ("X-Hermes-Triage-Tier", "tier/coding-worker") in sent


def test_proxy_rewrite_preserves_tools_and_streaming_fields():
    zp = _load_proxy()
    original = {
        "model": "tier/auto",
        "stream": True,
        "stream_options": {"include_usage": True},
        "tools": [{"type": "function",
                   "function": {"name": "read_file", "parameters": {}}}],
        "messages": [
            {"role": "user", "content": "Fix the bug"},
            {"role": "assistant", "content": "",
             "tool_calls": [{"id": "call_1", "type": "function",
                             "function": {"name": "read_file",
                                          "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ],
    }
    decision = {"ok": True, "tier": "tier/coding-worker", "band": "standard",
                "chosen_model": "deepseek/deepseek-v4.1-flash-1214",
                "decision_source": "deterministic_single"}
    new_body, model, tier_alias, out = zp._apply_auto_triage_decision(
        json.dumps(original).encode(), decision)
    parsed = json.loads(new_body)
    assert model == "deepseek/deepseek-v4.1-flash-1214"
    assert parsed["model"] == model
    assert tier_alias == "tier/coding-worker"
    assert out["ok"] is True
    # everything except model is byte-for-byte equivalent after parsing
    original["model"] = model
    assert parsed == original
    assert parsed["stream"] is True
    assert parsed["tools"][0]["function"]["name"] == "read_file"
    assert parsed["messages"][2]["tool_call_id"] == "call_1"


def test_proxy_rewrite_falls_back_on_killswitch_or_bad_decision():
    zp = _load_proxy()
    body = json.dumps({
        "model": "tier/auto",
        "messages": [{"role": "user", "content": "Fix the bug"}],
    }).encode()
    killed = {"ok": False, "killswitch": True, "tier": "tier/fleet-3",
              "chosen_model": None, "decision_source": "killswitch",
              "fallback_reason": "auto_tier_disabled"}
    out_body, model, tier_alias, decision = zp._apply_auto_triage_decision(
        body, killed)
    assert out_body == body and model == "tier/fleet-3"
    assert tier_alias is None and decision["killswitch"] is True

    # an ok decision without a concrete model must not loop back to tier/auto
    bogus = {"ok": True, "tier": "tier/coding-worker",
             "chosen_model": "tier/coding-worker"}
    _b, model, tier_alias, decision = zp._apply_auto_triage_decision(body, bogus)
    assert model == "tier/fleet-3" and tier_alias is None
    assert decision["ok"] is False
    assert decision["fallback_reason"] == "auto_non_concrete_choice"

    # malformed body fails open to manager-min, never raises
    _b, model, tier_alias, decision = zp._apply_auto_triage_decision(
        b"not json", {"ok": True, "tier": "tier/coding-worker",
                      "chosen_model": "model/a",
                      "decision_source": "deterministic_single"})
    assert model == "tier/fleet-3" and tier_alias is None
    assert decision["fallback_reason"] == "auto_body_rewrite_error"


def test_opencode_config_defaults_to_explicit_fleet_medium_and_keeps_tier_auto():
    doc = json.loads((ROOT / "state" / "opencode" / "opencode.json").read_text())
    # 2026-12-26: explicit quality bucket by default (fail-closed medium);
    # tier/auto remains selectable in the picker as an opt-in triage alias.
    assert doc["model"] == "zaiproxy/tier/fleet-3"
    assert doc["small_model"] == "zaiproxy/tier/fleet-1"
    models = doc["provider"]["zaiproxy"]["models"]
    assert "tier/fleet-3" in models and "tier/fleet-1" in models
    assert "tier/auto" in models
    assert models["tier/auto"]["name"] == "Fleet auto — Kev triage (live)"
    assert models["tier/auto"]["limit"]["context"] == 262144
    assert models["tier/auto"]["limit"]["output"] == 65536
    assert "tier/auto-1m" in models
    assert models["tier/auto-1m"]["limit"] == {"context": 1048576, "output": 65536}
    assert models["glm-5.3-flash"]["limit"]["context"] == 1048576
    assert "qwen4-35b-a3b" not in models
    assert "nemotron-3-super" in models  # tier/fleet-1 economy candidate
    # existing static tier aliases remain untouched
    assert "tier/manager-min" in models
    assert "tier/vision-plot" in models
    assert "tier/visual-consultant" in models

    # peer template (role 89 / T14) carries the same picker entry + default
    from jinja2 import Template
    tpl = (ROOT / "roles/89-router-peer-client/templates/opencode.json.j2").read_text()
    peer = json.loads(Template(tpl).render(
        router_peer_secret_file="/home/x/.config/opencode/secrets/router_share.key"))
    assert peer["model"] == "zaiproxy/tier/fleet-3"
    assert peer["small_model"] == "zaiproxy/tier/fleet-1"
    pmodels = peer["provider"]["zaiproxy"]["models"]
    assert "tier/fleet-3" in pmodels and "tier/fleet-1" in pmodels
    assert pmodels["tier/auto"]["name"] == "Fleet auto — Kev triage (live)"
    assert pmodels["tier/auto"]["limit"]["context"] == 262144
    assert "tier/auto-1m" in pmodels
    assert pmodels["tier/auto-1m"]["limit"]["context"] == 1048576
    assert pmodels["glm-5.3-flash"]["limit"]["context"] == 1048576
    assert "qwen4-35b-a3b" not in pmodels
    assert "nemotron-3-super" in pmodels  # tier/fleet-1 economy candidate


# ── context profiles (tier/auto-1m) & isolation ─────────────────────────────
def test_context_profiles_filter_candidates_and_fail_closed(monkeypatch):
    cfg = _cfg()

    costs = {"nemotron-3-super": 0.10, "gpt-5.5": 0.20,
             "deepseek/deepseek-v4.1-flash-1214": 0.05}

    def ret(models):
        return lambda *a, **k: ([_cand(m, cost=costs[m]) for m in models],
                                {"band": "standard", "requested_band": "standard",
                                 "tier": "tier/coding-worker"})

    monkeypatch.setattr(kp, "build_band_candidates",
                        ret(["nemotron-3-super", "gpt-5.5",
                             "deepseek/deepseek-v4.1-flash-1214"]))
    out = at.triage_task("Fix the bug", cfg=cfg,
                         context_profile="tier/auto")
    assert out["ok"] is True
    assert "nemotron-3-super" in out["eligible"]
    assert "gpt-5.5" in out["eligible"]
    assert out["chosen_model"] == "deepseek/deepseek-v4.1-flash-1214"

    out1m = at.triage_task("Fix the bug", cfg=cfg,
                           context_profile="tier/auto-1m")
    assert out1m["ok"] is True
    assert out1m["eligible"] == ["deepseek/deepseek-v4.1-flash-1214"]
    assert out1m["context_profile"] == "tier/auto-1m"

    monkeypatch.setattr(kp, "build_band_candidates", ret(["nemotron-3-super"]))
    bad = at.triage_task("Fix the bug", cfg=cfg,
                         context_profile="tier/auto-1m")
    assert bad["ok"] is False
    assert bad["fallback_reason"] == "no_eligible_candidates_for_context_profile"


def test_profile_stickiness_is_namespaced(monkeypatch):
    monkeypatch.setattr(
        kp, "build_band_candidates",
        lambda tier, priority, task_class, **kw: (
            [_cand()], {"band": "standard", "requested_band": "standard",
                        "tier": tier}))
    a = at.triage_request(task_text="hello", explicit_session="sess-x",
                          cfg=_cfg(), context_profile="tier/auto")
    b = at.triage_request(task_text="hello", explicit_session="sess-x",
                          cfg=_cfg(), context_profile="tier/auto-1m")
    assert a["ok"] is True and b["ok"] is True
    assert a["session_key"] == "sess-x"
    assert b["session_key"] == "tier/auto-1m:sess-x"
    assert "sess-x" in at._STICKY
    assert "tier/auto-1m:sess-x" in at._STICKY


def test_auto_1m_killswitch_uses_concrete_1m_fallback(tmp_path):
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bot" / ".disable_auto_tier").write_text("1")
    out = at.triage_request(task_text="hello", cfg=_cfg(),
                            context_profile="tier/auto-1m",
                            bot_dir=tmp_path / "bot")
    assert out["killswitch"] is True
    assert out["ok"] is True
    assert out["chosen_model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert out["context_profile"] == "tier/auto-1m"


def test_proxy_1m_profile_failure_payload_and_alias_detection():
    zp = _load_proxy()
    payload = zp._auto_profile_error_payload(
        {"fallback_reason": "no_eligible_candidates_for_context_profile"},
        "tier/auto-1m")
    assert payload["profile"] == "tier/auto-1m"
    assert payload["no_candidate_1m"] is True
    assert payload["fallback_reason"] == "no_eligible_candidates_for_context_profile"


def test_auto_triage_rejects_dominated_choice_and_logs_bang_for_buck(monkeypatch):
    m1214 = "deepseek/deepseek-v4.1-flash-1214"
    m1017 = "deepseek/deepseek-v4.1-flash-1017"
    c1214 = _cand(m1214, cost=0.05, score=20.0)
    c1017 = _cand(m1017, cost=0.05, score=20.0)
    for c in (c1214, c1017):
        c.update({"quality_score": 0.9, "bang_for_buck": {"coding": 18.0},
                  "headroom_per_dollar": {"coding": 0.0},
                  "composite_efficiency": 18.0})
    band = {"band": "standard", "requested_band": "standard", "source": "band",
            "dominated_models": {m1017: m1214}}
    monkeypatch.setattr(kp, "build_band_candidates",
                        lambda *a, **k: ([c1214, c1017], band))
    calls = []

    def decide(state, questions):
        calls.append(1)
        return {"model": "test-kev",
                "answers": {"best_model": {"type": "choice",
                                           "choice": m1017}},
                "_source": "ollama_cloud"}

    out = at.triage_task("Fix the bug", cfg=_cfg(), decide_fn=decide)
    assert calls  # ambiguous equal cost/score asked Kev
    assert out["chosen_model"] == m1214
    assert out["fallback_reason"] == "kev_choice_dominated"
    assert out["dominated_models"] == {m1017: m1214}
    assert out["deterministic_model"] == m1214
    assert out["kev_agreement"] is True
    assert out["quality_score"] == 0.9
    assert out["bang_for_buck"] == {"coding": 18.0}
    assert out["headroom_per_dollar"] == {"coding": 0.0}
    assert out["considered"][0]["bang_for_buck"] == {"coding": 18.0}
