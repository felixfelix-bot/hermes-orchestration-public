#!/usr/bin/env python3
"""A4 — cold_cross_family_review must credit the dedicated `reviewer_model:` field.

The gate credited a cross-family review when ANY `model:`/`reviewer_model:`
mention in the text named a family != the author's (it scanned RE_MODEL, which
matches a bare `model:` too). A verdict could therefore be credited by prose or
an unrelated model mention.

Hardened 2026-10-16 (pr/xfamily-openai-fallback): credit only via the dedicated
`reviewer_model:` field. This is DEDICATED-FIELD FILTERING (removes the bare
`model:` false-positive), NOT served-model provenance — binding credit to the
response metadata is the deferred header-binding work.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import gate_engine as ge  # noqa: E402

GATES = ge.load_gates(ge.REPO_GATES)


def _eval(text: str, author_model: str = "deepseek-flash") -> dict:
    return ge.evaluate("code", text, author_model, GATES)


def test_reviewer_model_line_credits():
    r = _eval("changes\nreviewer_model: kimi-k3\nAPPROVED\npushed to main\n")
    assert "cold_cross_family_review" in r["passed"], r


def test_bare_model_line_does_not_credit():
    # A bare `model:` mention (not `reviewer_model:`) must NOT credit the gate —
    # it is not evidence of what the reviewer SERVED as.
    r = _eval("built with model: kimi-k3\nAPPROVED\npushed to main\n")
    assert "cold_cross_family_review" in r["missing"], r


def test_same_family_reviewer_model_blocks():
    r = _eval("reviewer_model: deepseek-flash\nAPPROVED\npushed to main\n")
    assert "cold_cross_family_review" in r["missing"], r


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("PASS", name)
    print("cold review dedicated-field filtering: OK")
