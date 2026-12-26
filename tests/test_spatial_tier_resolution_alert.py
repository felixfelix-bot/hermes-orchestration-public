#!/usr/bin/env python3
"""Tests for spatial_tier_resolution_alert (served-model canary)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import spatial_tier_resolution_alert as st  # noqa: E402


def test_served_ok_families():
    assert st.served_ok("gpt-6-astra")
    assert st.served_ok("gpt-5.5")
    # family-level mode (no expected list) accepts any declared OpenAI slug
    assert st.served_ok("gpt-6-astra-pro")
    assert not st.served_ok("glm-4.6v")
    assert not st.served_ok("deepseek/deepseek-flash")
    assert not st.served_ok("")
    assert not st.served_ok(None)
    # substring must NOT be enough: a DeepSeek id containing "astra" fails
    assert not st.served_ok("deepseek-astra")
    assert not st.served_ok("zai/glm-5.3")
    assert st.served_ok("openai/gpt-6-astra")
    assert st.served_ok("gpt-5.6-terra")
    assert st.served_ok("gpt-6-sol")
    assert not st.served_ok("terra")  # bare suffix is not a model id
    assert not st.served_ok("openai/codex/gpt-5")
    assert not st.served_ok("codex/openai/gpt-5")


def test_probe_astra_is_ok():
    def ask(tier, image):
        return {"model": "gpt-6-astra",
                "choices": [{"message": {"content": "red"}}]}
    r = st.probe("tier/spatial-worker", ask=ask, retries=0)
    assert r["ok"] is True and r["served"] == "gpt-6-astra"


def test_probe_sub_astra_is_flagged():
    def ask(tier, image):
        return {"model": "glm-4.6v",
                "choices": [{"message": {"content": "red"}}]}
    r = st.probe("tier/spatial-worker", ask=ask, retries=0)
    assert r["ok"] is False and r["served"] == "glm-4.6v"


def test_probe_retries_transient_then_succeeds():
    calls = {"n": 0}

    def ask(tier, image):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("503 all candidate lanes busy")
        return {"model": "gpt-6-astra",
                "choices": [{"message": {"content": "red"}}]}
    r = st.probe("tier/spatial-worker", ask=ask, retries=1, pause=0)
    assert r["ok"] is True and calls["n"] == 2


def test_probe_persistent_failure_flags():
    def ask(tier, image):
        raise RuntimeError("503 busy")
    r = st.probe("tier/spatial-worker", ask=ask, retries=1, pause=0)
    assert r["ok"] is False and "503" in r["error"]


def test_evaluate_clean_and_dirty():
    ok = [{"tier": "a", "ok": True, "served": "gpt-6-astra"}]
    assert st.evaluate(ok, blind=False)["clean"] is True
    # blindness is informational; a served-ok run is clean
    assert st.evaluate(ok, blind=True)["clean"] is True
    assert st.evaluate(ok, blind=True)["quota_blind"] is True
    bad = ok + [{"tier": "b", "ok": False, "served": "glm-4.6v"}]
    out = st.evaluate(bad, blind=False)
    assert out["clean"] is False and out["sub_astra"][0]["tier"] == "b"


def test_quota_blind(tmp_path):
    p = tmp_path / "q.json"
    p.write_text(json.dumps({"error": "CodexAuthUnavailable: no oauth"}))
    assert st.quota_blind(p) is True
    p.write_text(json.dumps({"used_pct": 10}))
    assert st.quota_blind(p) is False
    assert st.quota_blind(tmp_path / "missing.json") is False


def test_main_exit_codes(monkeypatch, tmp_path, capsys):
    q = tmp_path / "q.json"
    q.write_text("{}")
    monkeypatch.setattr(st, "probe",
                        lambda t, **k: {"tier": t, "ok": True, "served": "gpt-6-astra"})
    assert st.main(["--no-alert", "--json", "--quota-file", str(q)]) == 0
    monkeypatch.setattr(st, "probe",
                        lambda t, **k: {"tier": t, "ok": False, "served": "glm-4.6v"})
    assert st.main(["--no-alert", "--json", "--quota-file", str(q)]) == 1


def test_main_alerts_on_sub_astra(monkeypatch, tmp_path):
    posted = {}

    class _OA:
        @staticmethod
        def post_alert(text, *, topic, cooldown_s=0.0, **_):
            posted["text"] = text
            posted["topic"] = topic
            return "posted"

    monkeypatch.setattr(st, "probe",
                        lambda t, **k: {"tier": t, "ok": False, "served": "glm-4.6v"})
    monkeypatch.setitem(sys.modules, "operator_alert", _OA)
    q = tmp_path / "q.json"
    q.write_text("{}")
    assert st.main(["--json", "--quota-file", str(q)]) == 1
    assert posted.get("topic") == "spatial-tier-resolution"
    assert "glm-4.6v" in posted.get("text", "")


def test_valid_completion_rejects_error_and_missing_model():
    assert st._valid_completion({"error": "503"})[0] is False
    # an error must win even alongside a partial choices body
    assert st._valid_completion({"error": {"message": "upstream failed"},
                                 "model": "gpt-5",
                                 "choices": [{"message": {"content": "red"}}]})[0] is False
    assert st._valid_completion({"choices": []})[0] is False
    assert st._valid_completion({"model": "gpt-6-astra"})[0] is False
    ok, served, _ = st._valid_completion(
        {"model": "gpt-6-astra", "choices": [{"message": {"content": "red"}}]})
    assert ok and served == "gpt-6-astra"


def test_probe_rejects_echoed_alias():
    def ask(tier, image):
        return {"model": tier, "choices": [{"message": {"content": "red"}}]}
    r = st.probe("tier/spatial-worker", ask=ask, retries=0)
    assert r["ok"] is False and "echoed" in r["error"]


def test_quota_blind_ignores_non_object_json(tmp_path):
    p = tmp_path / "q.json"
    p.write_text("[1,2,3]")
    assert st.quota_blind(p) is False


def test_main_rejects_blank_tiers():
    import pytest
    with pytest.raises(SystemExit):
        st.main(["--tiers", "  ", "--no-alert"])


def test_served_ok_strict_identity():
    cands = ["gpt-6-astra", "gpt-5.5", "gpt-5.6-terra", "glm-4.6v"]
    assert st.served_ok("gpt-6-astra", cands)
    assert st.served_ok("openai/gpt-6-astra", cands)
    # near-miss ids are NOT identity
    assert not st.served_ok("gpt-6-astra-pro", cands)
    assert not st.served_ok("gpt-6-astra:batch", cands)
    assert not st.served_ok("deepseek-astra", cands)


def test_probe_strict_rejects_near_miss():
    def ask(tier, image):
        return {"model": "gpt-6-astra-pro",
                "choices": [{"message": {"content": "red"}}]}
    r = st.probe("tier/vision-plot", ask=ask, retries=0,
                 expected=["gpt-6-astra"])
    assert r["ok"] is False and r["served"] == "gpt-6-astra-pro"


def test_load_tier_candidates(tmp_path):
    f = tmp_path / "tiers.yaml"
    f.write_text("tiers:\n  tier/vision-plot:\n    candidates: [gpt-6-astra]\n"
                 "  tier/empty:\n    candidates: []\n")
    got = st.load_tier_candidates(f)
    assert got == {"tier/vision-plot": ["gpt-6-astra"]}
    assert st.load_tier_candidates(tmp_path / "missing.yaml") == {}


def test_main_all_tiers_uses_declared_candidates(monkeypatch, tmp_path, capsys):
    f = tmp_path / "tiers.yaml"
    f.write_text("tiers:\n  tier/vision-plot:\n    candidates: [gpt-6-astra]\n"
                 "  tier/coding-worker:\n    candidates: [glm-5.3]\n")
    seen = []

    def fake_probe(t, **k):
        seen.append((t, k.get("expected")))
        return {"tier": t, "ok": True, "served": "x"}

    monkeypatch.setattr(st, "probe", fake_probe)
    q = tmp_path / "q.json"
    q.write_text("{}")
    assert st.main(["--all-tiers", "--tiers-file", str(f), "--no-alert",
                    "--json", "--quota-file", str(q)]) == 0
    assert seen == [("tier/vision-plot", ["gpt-6-astra"]),
                    ("tier/coding-worker", ["glm-5.3"])]
