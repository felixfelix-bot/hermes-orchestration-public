"""Tests for the Codex astra visual/spatial routing change (2026-10-06).

Covers:
  - min_vision/min_spatial/min_chart/min_schematic floors are enforced;
  - the astra-primary tiers are `resolution: listed` with astra first and every
    candidate has a benchmark entry (no silent empty_pool_fallback);
  - the Codex weekly-window budget guard reads its config fail-open;
  - tier/consultant no longer falls back to kimi-k3.
"""
from __future__ import annotations

import importlib.util
import json
import math
import pathlib
import sys
import time

import yaml

# Load the REPO flat_router by explicit path: test_flat_router.py puts
# ~/.hermes/bot on sys.path[0], so a bare  can resolve to
# the DEPLOYED (older) copy and silently skip the code under test here.
ENGINE = pathlib.Path(__file__).resolve().parent
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))
_SPEC = importlib.util.spec_from_file_location(
    "astra_flat_router", ENGINE / "flat_router.py")
fr = importlib.util.module_from_spec(_SPEC)
sys.modules["astra_flat_router"] = fr
_SPEC.loader.exec_module(fr)

ROOT = pathlib.Path(__file__).resolve().parents[2]
VISUAL_TIERS = ("tier/schematic-review", "tier/vision-plot",
                "tier/review-spatial", "tier/spatial-worker")

# A model whose only lane is openai_codex, used by the differential selection
# guard below (verified on this host: select_provider -> [("openai_codex", ...)]).
CODEX_PROBE_MODEL = "gpt-6-astra"


def _load():
    tiers = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())
    bench = yaml.safe_load((ROOT / "state/fleet/model_benchmarks.yaml").read_text())
    return tiers, bench


def test_visual_axis_floors_are_enforced():
    tier = {"candidates": ["m"], "min_vision": "basic"}
    bench = {"models": {"m": {"context_window": 1, "coding_class": "solid",
                              "tool_use": "good"}}}
    assert fr._model_passes_benchmarks("m", tier, bench) == "vision_below_min"
    bench["models"]["m"]["vision"] = "basic"
    assert fr._model_passes_benchmarks("m", tier, bench) is None


def test_astra_primary_tiers_are_listed_and_benchmarked():
    tiers, bench = _load()
    for name in VISUAL_TIERS:
        tier = tiers["tiers"][name]
        assert tier.get("resolution") == "listed", f"{name} not listed"
        assert "gpt-6-astra" in tier["candidates"], f"{name} missing astra"
        # astra-pro is an aspirational first candidate (not yet in the lane);
        # astra must be the first *deliverable* one.
        assert tier["candidates"][0] in ("gpt-6-astra-pro", "gpt-6-astra")
        for cand in tier["candidates"]:
            assert cand in bench["models"], f"{name}: {cand} has no benchmark entry"


def test_gpt6sol_fails_chart_floor():
    _tiers, bench = _load()
    tier = {"candidates": ["gpt-6-sol"], "min_chart": "basic"}
    assert fr._model_passes_benchmarks("gpt-6-sol", tier, bench) == "chart_below_min"


def test_astra_passes_all_visual_tier_floors():
    tiers, bench = _load()
    for name in VISUAL_TIERS:
        assert fr._model_passes_benchmarks(
            "gpt-6-astra", tiers["tiers"][name], bench) is None


def test_consultant_no_longer_falls_back_to_kimi():
    tiers, _ = _load()
    assert tiers["tiers"]["tier/consultant"]["fallback_model"] != "kimi-k3"


def test_codex_budget_cap_is_removed():
    """ADR-021: the binary Codex weekly cap is GONE, not merely disabled.

    `_codex_budget_exceeded` hard-skipped the openai_codex lane once
    codex_quota.json crossed weekly_cap_pct (20%) — with 80% of the window still
    available. The lane is now priced continuously by `_codex_scarcity`, so the
    cap must not be reintroduced.
    """
    assert not hasattr(fr, "_codex_budget_exceeded")


def test_no_codex_budget_gate_survives_in_executable_code():
    """Cold-review finding F7 (gpt-5.6-terra): a symbol-removal assert alone is
    not a behavioural guard.

    `not hasattr(...)` passes if an equivalent budget/quota gate is reintroduced
    under ANOTHER helper, or inline in lane selection. This walks flat_router's
    AST — comments are not AST nodes, so the surviving prose references to the
    cap do not trip it — and fails if any executable path mentions the retired
    config filename or its knob. That is the reintroduction class the cap came
    from: `os.path.join(_BOT_DIR, "codex_budget.json")` is a string CONSTANT.
    """
    import ast as _ast
    tree = _ast.parse((ENGINE / "flat_router.py").read_text())
    offenders = []
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Constant) and isinstance(node.value, str):
            if "codex_budget" in node.value or "weekly_cap_pct" in node.value:
                offenders.append((getattr(node, "lineno", "?"), node.value[:60]))
    assert offenders == [], (
        "an executable code path still reads the retired Codex budget cap "
        f"(line, literal): {offenders}")


def test_codex_cap_shaped_config_cannot_downgrade_or_price_out_codex(
        tmp_path, monkeypatch):
    """Cold-review finding F7, behavioural arm.

    Plant EXACTLY the config that used to trigger the hard skip — a
    `codex_budget.json` with `enabled: true, weekly_cap_pct: 20` — and put the
    weekly window ABOVE that cap (25%: the 80%-headroom case the cap mis-priced).
    Two things must both hold:

      * the pinned fallback is NOT downgraded, and
      * `_codex_scarcity` keeps the lane PRICED (finite) rather than excluded.

    Hermetic on purpose: `_CODEX_QUOTA_FILE` / `_CODEX_BACKOFF_OFF` are
    module-level constants pinned at import to the LIVE bot dir, so they are
    redirected here too, and the policy knobs are pinned explicitly (an
    `enabled: false` knob would return 1.0 for the wrong reason). The non-exempt
    curve is exercised with a NON-OpenAI model id, because a pinned
    spatial/vision request is deliberately exempt (`spatial_exempt`).
    """
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_CODEX_QUOTA_FILE",
                        str(tmp_path / "codex_quota.json"))
    monkeypatch.setattr(fr, "_CODEX_BACKOFF_OFF",
                        str(tmp_path / ".disable_codex_price_backoff"))
    monkeypatch.setattr(fr, "_codex_knobs", lambda: {
        "enabled": True, "hard_cap": 0.95, "price_skew": 0.8,
        "quota_backoff": {}, "spatial_exempt": True})

    (tmp_path / "codex_budget.json").write_text(
        json.dumps({"enabled": True, "weekly_cap_pct": 20.0}))
    (tmp_path / "codex_quota.json").write_text(json.dumps({"used_pct": 25.0}))

    # 1. no downgrade of a pinned Codex fallback, above the old cap...
    assert fr._codex_safe_fallback({"fallback_model": "gpt-6-astra"}) == "gpt-6-astra"
    # ...and still none at deliberate exhaustion
    (tmp_path / "codex_quota.json").write_text(json.dumps({"used_pct": 99.0}))
    assert fr._codex_safe_fallback({"fallback_model": "gpt-6-astra"}) == "gpt-6-astra"

    # 2. the lane is PRICED, not excluded. The old cap made 20% a BINARY lock;
    #    ADR-021 makes it a price. At 25% the lane must still be dialable...
    (tmp_path / "codex_quota.json").write_text(json.dumps({"used_pct": 25.0}))
    mult = fr._codex_scarcity("deepseek/deepseek-flash")
    assert mult is not None and math.isfinite(mult), (
        f"a 20%-cap-shaped config priced the codex lane out at 25% used "
        f"(mult={mult}) — the retired hard cap is back in a new form")
    # ...and the knob must actually be consulted: at hard_cap it IS +inf, so the
    # finite result above is a real curve reading, not a disabled-lane 1.0.
    (tmp_path / "codex_quota.json").write_text(json.dumps({"used_pct": 96.0}))
    assert fr._codex_scarcity("deepseek/deepseek-flash") == float("inf")


def test_codex_lane_selection_is_invariant_to_the_retired_cap_config(
        tmp_path, monkeypatch):
    """Cold-review findings R1 / S1 (rounds 2-3), closed over the WHOLE surface.

    Round 2 named the bypass the narrower F7 guards leave open: "a reviewer could
    add a 20% gate inside ``select_provider()`` using a renamed config key or
    hard-coded ``0.20``". Round 3 then narrowed further: a differential probe on
    ONE model could be defeated by a gate limited "to another Codex model or task
    type".

    So this drives the REAL ``select_provider()`` (no monkeypatched selector) for
    EVERY model the ``openai_codex`` lane declares — read from the registry, not
    hard-coded, so a newly added Codex slug is covered the day it lands — and
    asserts a DIFFERENTIAL property for each: the candidate list must be
    IDENTICAL with and without the retired cap config
    (``codex_budget.json {enabled: true, weekly_cap_pct: 20}`` +
    ``codex_quota.json {used_pct: 99}``), which is exactly the state in which the
    old gate skipped the lane.

    A reintroduced cap changes a ``with-cap`` snapshot and fails here — whatever
    it is called, wherever it lives, and for whichever Codex model it is scoped
    to. Differential rather than absolute on purpose: an absolute "the lane must
    be present" assert would encode THIS host's key/wiring state. Non-empty
    snapshots are asserted separately so the equality cannot pass vacuously; the
    vacuity check is reported as a SKIP-style xfail-free warning, not a silent
    pass, when the host has no Codex lane wired at all.
    """
    cap_on = tmp_path / "with-cap"
    cap_on.mkdir()
    (cap_on / "codex_budget.json").write_text(
        json.dumps({"enabled": True, "weekly_cap_pct": 20.0}))
    (cap_on / "codex_quota.json").write_text(json.dumps({"used_pct": 99.0}))
    cap_off = tmp_path / "without-cap"
    cap_off.mkdir()

    codex_models = sorted(
        m for m in fr.PROVIDER_MODELS.get("openai_codex", ()) if m)
    assert codex_models, (
        "the openai_codex lane declares no models — the differential guard has "
        "nothing to probe, so this test would be vacuous")

    def snapshot(bot_dir, model):
        monkeypatch.setattr(fr, "_BOT_DIR", str(bot_dir))
        cands = fr.select_provider(model=model, task_type="coding")
        return [(c.name, c.effective_cost) for c in cands]

    mismatches, empty = [], []
    for model in codex_models:
        with_cap = snapshot(cap_on, model)
        without_cap = snapshot(cap_off, model)
        if not with_cap:
            empty.append(model)
        elif with_cap != without_cap:
            mismatches.append((model, with_cap, without_cap))

    assert mismatches == [], (
        "the retired Codex budget cap still influences lane SELECTION — a "
        "cap-shaped config changed the candidate list for these Codex models:\n"
        + "\n".join(f"  {m}: with={w} without={wo}" for m, w, wo in mismatches))

    # Vacuity guard. Reported explicitly rather than silently passing: on a host
    # with no Codex lane (no key / no wiring) the differential comparison above
    # is trivially true for every model and proves nothing.
    assert len(empty) < len(codex_models) or empty == [], (
        f"no Codex model resolved to any candidate on this host "
        f"({len(empty)}/{len(codex_models)} empty) — the differential guard "
        f"is VACUOUS here and must be re-run where the lane is wired")


def test_listed_resolution_picks_first_candidate(tmp_path, monkeypatch):
    tiers, bench = _load()
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_tier_registry", lambda: (tiers, bench))
    monkeypatch.setattr(fr, "_lane_has_key", lambda name: True)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))

    def fake_select(model, **kwargs):
        return [fr.ProviderCandidate(name="openai_codex", model=model,
                                     effective_cost=0.5,
                                     dispatch_fn=lambda *a, **k: None,
                                     reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)
    tier = tiers["tiers"]["tier/schematic-review"]
    model, reason, _cost, _considered = fr._tier_resolve_uncached("tier/schematic-review")
    # listed resolution returns the FIRST qualifying candidate in order
    assert model == tier["candidates"][0]
    assert reason == "listed_priority"


def test_spatial_tier_fallbacks_are_astra():
    tiers, _ = _load()
    for name in VISUAL_TIERS:
        assert tiers["tiers"][name]["fallback_model"] == "gpt-6-astra"


def test_codex_safe_fallback_returns_pin_verbatim(tmp_path, monkeypatch):
    """No budget branch: a spent Codex window no longer downgrades the pin."""
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    (tmp_path / "codex_quota.json").write_text(json.dumps({"used_pct": 99.0}))
    assert fr._codex_safe_fallback({"fallback_model": "gpt-6-astra"}) == "gpt-6-astra"
    assert fr._codex_safe_fallback({"fallback_model": "glm-5.3"}) == "glm-5.3"
    assert fr._codex_safe_fallback({}) == ""


def test_model_budget_multiplier(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    assert fr._model_budget_multiplier("kimi-k3") == 1.0          # no config
    (tmp_path / "model_budget.json").write_text(json.dumps({
        "enabled": True, "window_hours": 1.0,
        "kill_switch": ".disable_model_budget",
        "models": {"kimi-k3": {"max_calls_per_hour": 2, "penalty": 1000.0}}}))
    db = tmp_path / "zai_usage.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE api_calls (ts REAL, status_code INT, "
                 "model TEXT, completion_tokens INT)")
    now = time.time()
    conn.executemany("INSERT INTO api_calls VALUES (?,?,?,?)",
                     [(now, 200, "kimi-k3", 5)] * 3)
    conn.commit(); conn.close()
    assert fr._model_budget_multiplier("kimi-k3") == 1000.0        # over budget
    conn = sqlite3.connect(str(db)); conn.execute("DELETE FROM api_calls")
    conn.commit(); conn.close()
    assert fr._model_budget_multiplier("kimi-k3") == 1.0          # under budget
    (tmp_path / ".disable_model_budget").write_text("")
    conn = sqlite3.connect(str(db))
    conn.executemany("INSERT INTO api_calls VALUES (?,?,?,?)",
                     [(now, 200, "kimi-k3", 5)] * 3)
    conn.commit(); conn.close()
    assert fr._model_budget_multiplier("kimi-k3") == 1.0          # kill-switch
    assert fr._model_budget_multiplier("glm-5.3") == 1.0          # not budgeted


def test_lane_capacity_live_overlay(monkeypatch):
    static = {"lanes": {"ollama_cloud": {"kind": "subscription",
                                         "included": 500000000, "remaining": 0}}}
    now = time.time()
    live = {"collected_at": now, "_source": "router_quota", "lanes": {
        "ollama_cloud": {"included": 500000000, "used": 362000000,
                         "remaining": 138000000, "measured_at": now}}}

    def fake(name):
        return {"lane_capacity.json": static,
                "lane_capacity_live.json": live}.get(name, {})

    monkeypatch.setattr(fr, "_load_alloc_config", fake)
    assert fr._lane_capacity("ollama_cloud")["remaining"] == 138000000
    # stale overlay is ignored -> seed retained
    live["collected_at"] = now - 3 * 3600
    assert fr._lane_capacity("ollama_cloud")["remaining"] == 0
    # unknown lane -> empty
    assert fr._lane_capacity("nope") == {}
