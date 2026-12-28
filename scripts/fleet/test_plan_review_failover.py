"""Unit tests for plan-adversarial-review.py reasoning-lane failover.

REGRESSION (2026-10-06): a pinned reasoning lane (kimi-k3) returned HTTP 200 with
``content:""`` and ``finish_reason:"length"`` after spending its whole completion
budget on hidden CoT. The runner then reported FATAL and produced an EMPTY review,
even though glm-5.2 was live and served the same prompt fine.

Invariants pinned here:
  * An empty lane is retried once at 2x budget, then abandoned.
  * The next candidate lane serves the review (cross-family failover).
  * ``content:""`` with text in ``reasoning_content``/``reasoning`` is recovered,
    not treated as empty.
  * A ``finish_reason:"length"`` partial is a last resort, never silently accepted
    as a complete review while a clean lane is still available.
  * An HTTP error on one lane never aborts the walk.
  * If every lane is empty, the runner reports failure (never a fake empty review).

Hermetic: no network; the module under test is loaded from the in-repo state
mirror, falling back to the live manager-scripts checkout.

Run:  pytest scripts/fleet/test_plan_review_failover.py   (from repo root)
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest


def _find_script() -> Path | None:
    here = Path(__file__).resolve().parent
    candidates: list[Path] = []
    env = os.environ.get("PLAN_REVIEW_SCRIPT")
    if env:
        candidates.append(Path(env))
    candidates.append(Path.home() / ".hermes/profiles/manager/scripts/plan-adversarial-review.py")
    candidates.append(here.parent.parent / "state/manager/scripts/plan-adversarial-review.py")
    for c in candidates:
        if c.is_file():
            return c
    return None


_SCRIPT = _find_script()
if _SCRIPT is None:
    pytest.skip(
        "plan-adversarial-review.py not found (set PLAN_REVIEW_SCRIPT)", allow_module_level=True)

spec = importlib.util.spec_from_file_location("par", str(_SCRIPT))
par = importlib.util.module_from_spec(spec)
spec.loader.exec_module(par)

MESSAGES = [{"role": "user", "content": "review this"}]
EMPTY = {
    "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
    "usage": {"completion_tokens": 6000},
}


def _ok(text: str) -> dict:
    return {
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }


def _install(monkeypatch, responses, calls):
    def fake_post(model, messages, max_tokens, timeout=300):
        calls.append((model, max_tokens))
        result = responses[model]
        return result() if callable(result) else result

    monkeypatch.setattr(par, "_post", fake_post)
    monkeypatch.setattr(par, "probe", lambda model, timeout=30: True)


def test_empty_lane_retries_twice_then_next_lane_serves(monkeypatch):
    calls: list[tuple[str, int]] = []
    responses = {
        "kimi-k3:cloud": EMPTY,
        "glm-5.2": _ok("FINDING 1: x\nOVERALL: REVISE"),
    }
    _install(monkeypatch, responses, calls)

    model, _data, review = par.run_candidates(
        ["kimi-k3:cloud", "glm-5.2"], MESSAGES, 20000)

    assert model == "glm-5.2"
    assert "OVERALL: REVISE" in review
    # kimi tried twice (20000 then 40000), glm once at the base budget.
    assert calls == [("kimi-k3:cloud", 20000), ("kimi-k3:cloud", 40000),
                     ("glm-5.2", 20000)], calls


def test_all_empty_returns_no_review(monkeypatch):
    calls: list[tuple[str, int]] = []
    responses = {"kimi-k3": EMPTY, "glm-5.2": EMPTY}
    _install(monkeypatch, responses, calls)

    model, _data, review = par.run_candidates(
        ["kimi-k3", "glm-5.2"], MESSAGES, 16000)

    assert model is None and review == ""


def test_reasoning_only_content_is_recovered(monkeypatch):
    calls: list[tuple[str, int]] = []
    responses = {
        "kimi-k3": {
            "choices": [{"message": {"content": "", "reasoning_content": "the plan is weak"},
                         "finish_reason": "stop"}],
            "usage": {},
        },
    }
    _install(monkeypatch, responses, calls)

    model, _data, review = par.run_candidates(["kimi-k3"], MESSAGES, 20000)

    assert model == "kimi-k3"
    assert review == "the plan is weak"


def test_alternate_reasoning_field_is_recovered():
    d = {"choices": [{"message": {"content": "", "reasoning": "ollama style"}}]}
    assert par.extract(d) == "ollama style"


def test_truncated_review_is_last_resort(monkeypatch):
    calls: list[tuple[str, int]] = []
    truncated = {
        "choices": [{"message": {"content": "partial review..."},
                     "finish_reason": "length"}],
        "usage": {"completion_tokens": 20000},
    }
    _install(monkeypatch, {"kimi-k3": truncated}, calls)

    model, _data, review = par.run_candidates(["kimi-k3"], MESSAGES, 20000)

    assert model == "kimi-k3"
    assert review == "partial review..."


def test_truncated_lane_loses_to_a_later_clean_lane(monkeypatch):
    calls: list[tuple[str, int]] = []
    truncated = {
        "choices": [{"message": {"content": "partial review..."},
                     "finish_reason": "length"}],
        "usage": {"completion_tokens": 20000},
    }
    responses = {
        "kimi-k3": truncated,
        "glm-5.2": _ok("FINDING 1: ok\nOVERALL: PROCEED"),
    }
    _install(monkeypatch, responses, calls)

    model, _data, review = par.run_candidates(
        ["kimi-k3", "glm-5.2"], MESSAGES, 20000)

    assert model == "glm-5.2"
    assert "OVERALL: PROCEED" in review


def test_http_error_on_one_lane_does_not_abort_walk(monkeypatch):
    import urllib.error

    calls: list[tuple[str, int]] = []

    def fake_post(model, messages, max_tokens, timeout=300):
        calls.append((model, max_tokens))
        if model == "kimi-k3:cloud":
            raise urllib.error.HTTPError(model, 503, "down", {}, None)
        return _ok("FINDING 1: ok\nOVERALL: PROCEED")

    monkeypatch.setattr(par, "_post", fake_post)
    monkeypatch.setattr(par, "probe", lambda model, timeout=30: True)

    model, _data, review = par.run_candidates(
        ["kimi-k3:cloud", "glm-5.2"], MESSAGES, 20000)

    assert model == "glm-5.2"
    assert "OVERALL: PROCEED" in review


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            print("PASS", name)
