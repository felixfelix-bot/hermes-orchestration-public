#!/usr/bin/env python3
"""Unit tests for the reviewer quality floor (§15; operator 2026-09-13): the
GLM-family reviewer must be glm-5.3, never glm-4.5-flash/-air. Run:
  python3 -m pytest tests/test_review_router_floor.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "state" / "manager" / "scripts" / "review_router.py"


def _load():
    spec = importlib.util.spec_from_file_location("rr", SRC)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


rr = _load()
rr.probe_model = lambda model, timeout=20: True  # no network

POOL = {
    "worker-reviewer-glm": ("glm-5.3", "zhipu"),
    "worker-reviewer-kimi": ("kimi-k3", "moonshot"),
}


def test_glm_family_never_downgrades_to_flash():
    # glm-5.3 has no live lane; only glm-4.5-flash (weak) and kimi are up.
    avail = {"glm-4.5-flash", "glm-4.5-air", "kimi-k3"}
    cands = rr.pick_reviewer("deepseek", POOL, avail, 0, {})
    fams = {c[2] for c in cands}
    assert "zhipu" not in fams, cands
    assert all(c[1] != "glm-4.5-flash" for c in cands)
    assert any(c[2] == "moonshot" for c in cands)


def test_glm_family_uses_glm53_when_live():
    avail = {"glm-5.3", "glm-4.5-flash", "kimi-k3"}
    cands = rr.pick_reviewer("deepseek", POOL, avail, 0, {})
    glm = [c for c in cands if c[2] == "zhipu"]
    assert glm and glm[0][1] == "glm-5.3"


# ── Tencent Hy4-preview cross-family reviewer (2026-09-27, pr/hy4-reviewer) ──
# RED-first contract for the "hy4-reviewer" change: tencent/hy4-preview is
# carried by EXACTLY two wired lanes — openrouter (funded, live 2026-09-27) and
# deepinfra (registered, currently unfunded -> inert). It is the fleet's only
# Tencent-family reviewer lane, so it must be a real candidate and its
# dispatch-translated native id must resolve on each lane.
ENGINE = HERE.parent / "scripts" / "engine"


def _router():
    """The REPO engine copy — the source of truth this contract is about.

    Both engine modules bootstrap their own sys.path, and the LIVE router dir
    (~/.hermes/bot) ends up ahead of ``scripts/engine``; a bare
    ``import flat_router``/``import zai_proxy`` therefore resolves to the
    DEPLOYED modules and this test would be asserting deploy state (absent
    before deploy, present after). Load both from ``scripts/engine`` by path —
    ``sys.modules`` takes precedence over ``sys.path``, so flat_router's own
    ``import zai_proxy`` picks up the repo copy bound here.
    """
    import importlib.util
    import sys

    sys.path.insert(0, str(ENGINE))
    if not str(getattr(sys.modules.get("zai_proxy"), "__file__", "")).startswith(str(ENGINE)):
        zspec = importlib.util.spec_from_file_location("zai_proxy", ENGINE / "zai_proxy.py")
        zmod = importlib.util.module_from_spec(zspec)
        sys.modules["zai_proxy"] = zmod
        zspec.loader.exec_module(zmod)
    sys.modules.pop("flat_router", None)
    bspec = importlib.util.spec_from_file_location("flat_router", ENGINE / "flat_router.py")
    bmod = importlib.util.module_from_spec(bspec)
    sys.modules["flat_router"] = bmod
    bspec.loader.exec_module(bmod)
    return bmod


def _candidates(model: str):
    import contextlib
    import io

    fr = _router()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fr.select_provider(model, task_type="review")


def test_hy4_preview_alias_resolves_to_canonical_id():
    fr = _router()
    assert fr.canonicalize_model("hy4") == "tencent/hy4-preview"
    assert fr.canonicalize_model("hy4-preview") == "tencent/hy4-preview"
    assert fr.canonicalize_model("tencent/hy4-preview") == "tencent/hy4-preview"


def test_hy4_preview_is_a_live_reviewer_on_openrouter():
    """2026-10-15 (operator decision): tencent/hy4-preview was re-enabled on the
    OpenRouter lane, its sole carrier (deepinfra stays DeepSeek-V4.1-Flash-only
    by its substitution directive). hy4 is the fleet's cheapest known-good
    cross-family reviewer while the $0 default (glm-5.3, z.ai `ours`) is
    weekly-exhausted. It must be a real, funded candidate — not the +inf
    fallback — or cross-family review fails closed again.

    (Pre-2026-10-12 this asserted a positive candidate on openrouter AND
    deepinfra; 2026-10-12/14 → orphaned; 2026-10-15 → openrouter-only.)
    """
    cands = _candidates("tencent/hy4-preview")
    by_name = {c.name: c for c in cands if c.name != "fallback"}
    assert "openrouter" in by_name, sorted(by_name)
    assert by_name["openrouter"].model == "tencent/hy4-preview"
    assert by_name["openrouter"].effective_cost != float("inf")
    # deepinfra must NOT carry it (flash-only contract)
    assert "deepinfra" not in by_name, sorted(by_name)


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1; print("FAIL", name, exc)
    sys.exit(1 if failed else 0)


# ── 2026-10-10: OpenAI (gpt-6-astra) reviewer floor ──────────────────────────
def test_openai_reviewer_floor_tier_spatial():
    # gpt-6-astra meets tier/review-spatial floors, so enabling the inference
    # (gpt-* -> tier/review-spatial) validates OpenAI reviews instead of skipping.
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
    import gate_engine as ge
    assert ge.review_benchmark_floor_ok("gpt-6-astra", "tier/review-spatial") is True
