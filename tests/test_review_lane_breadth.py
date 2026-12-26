#!/usr/bin/env python3
"""Reviewer-family lane breadth: no scope change may silently orphan a reviewer.

Complements `reviewer_coverage_check.py` (G6) with a CI-time invariant: every
cross-family reviewer family the fleet relies on must be registered on >=1 lane.
A future "SCOPE: DeepSeek-only" directive that removed the last carrier of a
reviewer family would break cross-family reviews; this fails loudly instead.

Loads the REPO engine copy (the source of truth), like
tests/test_review_router_floor.py.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"

# family -> a representative reviewer model (state/fleet/review_family_priority.json)
REQUIRED = {
    "zhipu": "glm-5.3",
    "moonshot": "kimi-k3",
    "openai": "gpt-6-astra",
    # 2026-10-15 (pr/hy4-openrouter-reviewer): tencent REGAINED a carrier —
    # tencent/hy4-preview re-enabled on the openrouter lane (its sole carrier;
    # deepinfra stays DeepSeek-flash-only). Promoted from KNOWN_ORPHANED to
    # REQUIRED so the breadth guard now covers it.
    "tencent": "tencent/hy4-preview",
    # 2026-10-16 (pr/xfamily-openai-fallback): the Qwen family entry was REMOVED
    # (its single candidate was undeliverable; tier/row/profile retired by
    # operator decision). Re-add the family here if a Qwen lane returns.
}

# No reviewer family is currently orphaned. If a future scope change removes the
# last carrier of a family, move it here with a note (see git history for the
# tencent entry that lived here 2026-10-12 → 2026-10-15).
KNOWN_ORPHANED: dict[str, str] = {}


def _fr():
    sys.path.insert(0, str(ENGINE))
    spec = importlib.util.spec_from_file_location(
        "flat_router", ENGINE / "flat_router.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["flat_router"] = m
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        spec.loader.exec_module(m)
    return m


def _lanes_for(fr, model: str) -> list[str]:
    return [lane for lane, models in fr.PROVIDER_MODELS.items() if model in models]


def test_required_review_families_have_a_lane():
    fr = _fr()
    missing = {fam: model for fam, model in REQUIRED.items()
               if not _lanes_for(fr, model)}
    assert not missing, (
        "reviewer families with NO registered lane — cross-family review would "
        f"fail closed for them: {missing}")


def test_no_reviewer_family_is_orphaned():
    """Every KNOWN_ORPHANED family must genuinely have no carrier. When a family
    regains a lane, promote it to REQUIRED and remove it from KNOWN_ORPHANED so
    the breadth guard covers it (as tencent was on 2026-10-15)."""
    fr = _fr()
    for fam, model in KNOWN_ORPHANED.items():
        lanes = _lanes_for(fr, model)
        assert lanes == [], (
            f"{model} ({fam}) regained a lane ({lanes}); move it into REQUIRED "
            "and remove it from KNOWN_ORPHANED so it is covered by the breadth guard")


if __name__ == "__main__":
    test_required_review_families_have_a_lane()
    test_no_reviewer_family_is_orphaned()
    print("review lane breadth: OK")
