#!/usr/bin/env python3
"""Family-invariant review routing (2026-10-15).

A review must be answered by the requested FAMILY or fail closed. The D-138
sibling fallback previously served glm->deepseek (class_fallback), so a verdict
could be recorded cross-family while actually produced by the author's own family.

These tests pin:
  * `flat_router.model_family` mapping (the single source of truth);
  * `zai_proxy._resolve_fallback_model(require_family=...)`: same-family rung
    allowed, cross-family rung skipped (fail closed when none remain);
  * `_is_review_request` recognition;
  * the handler threads the constraint into both fallback paths.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(HERE))

import flat_router as fr  # noqa: E402


def _zp():
    spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_model_family_map():
    assert fr.model_family("glm-5.3") == "zhipu"
    assert fr.model_family("glm-5.2") == "zhipu"
    assert fr.model_family("kimi-k3") == "moonshot"
    assert fr.model_family("qwen3.6-35b") == "alibaba"
    assert fr.model_family("deepseek/deepseek-flash") == "deepseek"
    assert fr.model_family("gpt-6-astra") == "openai"
    assert fr.model_family("tencent/hy4-preview") == "tencent"
    assert fr.model_family("tier/review-glm") == "zhipu"


def test_is_review_request():
    zp = _zp()
    assert zp._is_review_request("tier/review-glm", {}) is True
    assert zp._is_review_request("glm-5.3", {"X-Task-Type": "review"}) is True
    assert zp._is_review_request("glm-5.3", {"X-Task-Type": "review ".strip()}) is True
    assert zp._is_review_request("glm-5.3", {}) is False
    assert zp._is_review_request("glm-5.3", {"X-Task-Type": "coding"}) is False


def test_family_invariant_fallback(monkeypatch):
    zp = _zp()
    monkeypatch.setattr(zp, "_load_model_fallbacks",
                        lambda: {"glm-5.3": ["deepseek/deepseek-flash", "glm-5.2"]})
    monkeypatch.setattr(zp, "_candidates_deliverable", lambda c: True)
    monkeypatch.setattr(fr, "select_provider",
                        lambda model, caller_class="internal": ["cand"])
    monkeypatch.setattr(fr, "class_fallback_models",
                        lambda model, caller_class="internal": [])

    # No constraint: the first rung (a DIFFERENT family) is served today.
    assert zp._resolve_fallback_model("glm-5.3")[0] == "deepseek/deepseek-flash"

    # require_family=zhipu: the deepseek rung is skipped, the glm rung is taken.
    m, c = zp._resolve_fallback_model("glm-5.3", require_family="zhipu")
    assert m == "glm-5.2" and c, (m, c)

    # require_family=moonshot: no rung qualifies -> fail closed (never deepseek).
    assert zp._resolve_fallback_model("glm-5.3", require_family="moonshot") == (None, [])


def test_handler_threads_the_family_constraint():
    src = (HERE / "zai_proxy.py").read_text()
    assert "self._review_requested = _is_review_request(original_model, self.headers)" in src
    assert "self._review_family = _model_family(original_model)" in src
    assert "require_family=getattr(self, \"_review_family\", None)" in src
    # tier-fallback lanes are family-filtered too
    assert "_tier_fallback_model\", \"\")) == _rf" in src


def test_served_family_guard_fails_closed():
    zp = _zp()
    assert zp._served_family_allowed("glm-5.3", "zhipu") is True
    assert zp._served_family_allowed("deepseek/deepseek-flash", "zhipu") is False
    assert zp._served_family_allowed("deepseek/deepseek-flash", None) is True
    # an unregistered model cannot prove its family -> refused for a review
    assert zp._served_family_allowed("mystery-model-xyz", "zhipu") is False


def test_provenance_headers_carry_served_and_requested_family():
    zp = _zp()
    h = dict(zp._provenance_headers("glm-5.3", "glm-5.3", "zhipu"))
    assert h["X-Hermes-Served-Model"] == "glm-5.3"
    assert h["X-Hermes-Served-Family"] == "zhipu"
    assert h["X-Hermes-Requested-Family"] == "zhipu"
    assert "X-Hermes-Family-Mismatch" not in h

    bad = dict(zp._provenance_headers("tier/review-glm",
                                      "deepseek/deepseek-flash", "zhipu"))
    assert bad["X-Hermes-Served-Family"] == "deepseek"
    assert bad["X-Hermes-Family-Mismatch"] == "1"

    # non-review: served provenance only, no requested-family claim
    plain = dict(zp._provenance_headers("glm-5.3", "glm-5.3"))
    assert plain["X-Hermes-Served-Family"] == "zhipu"
    assert "X-Hermes-Requested-Family" not in plain
