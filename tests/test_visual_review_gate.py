#!/usr/bin/env python3
"""Truth table for the visual_review gate (D-128 visual/spatial quality gate).

Scope: the gate is self-skipping for ordinary code cards and fail-closed for
cards that declare a visual artefact. It reproduces the D-144 delivery_evidence
traps: the aggregate blob leads with card instructions, and a lax
``reviewer model:``-style regex would credit invalid evidence.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
import gate_engine as ge  # type: ignore

GATES = ge.load_gates()
TEMPLATE = ge.load_gates(ge.REPO_GATES)

CI_OK = {"verdict": "green", "exit": 0,
         "workflows": [{"workflow": "ci.yml", "conclusion": "success"}]}


def _template_without_visual_review():
    """A code tier whose require list deliberately omits visual_review."""
    g = dict(TEMPLATE)
    g["tiers"] = dict(g["tiers"])
    g["tiers"]["code"] = dict(g["tiers"]["code"])
    g["tiers"]["code"]["require"] = [
        r for r in g["tiers"]["code"]["require"] if r != "visual_review"
    ]
    return g


def _eval(text, *, author_model, visual_declared=False, visual_text=""):
    return ge.evaluate(
        "code", text, author_model, TEMPLATE,
        ci_result=CI_OK,
        secrets_hits=[],
        review_artifact=True,
        review_published=True,
        consolidated=True,
        review_benchmark_floor=True,
        pr_branch=True,
        live_drift=[],
        playbook_check=True,
        delivery_text="",
        visual_declared=visual_declared,
        visual_text=visual_text,
    )


def test_ordinary_code_card_is_not_triggered_and_gate_is_absent():
    text = "pytest: 42 passed\nci_evidence repo=o/r head=abc1234 ref=refs/heads/pr/x\nreviewer_model: worker-reviewer-ds\nVERDICT: APPROVED\npushed to origin/pr/x"
    r = _eval(text, author_model="glm-5.3")
    assert "visual_review" not in r["missing"], "untriggered gate must not be missing"
    assert "visual_review" not in r["passed"], "untriggered gate must not be silently passed"


def test_ordinary_code_card_same_result_with_gate_removed():
    text = "pytest: 42 passed\nci_evidence repo=o/r head=abc1234 ref=refs/heads/pr/x\nreviewer_model: worker-reviewer-ds\nVERDICT: APPROVED\npushed to origin/pr/x"
    r = _eval(text, author_model="glm-5.3")
    g2 = _template_without_visual_review()
    r2 = ge.evaluate(
        "code", text, "glm-5.3", g2,
        ci_result=CI_OK, secrets_hits=[], review_artifact=True,
        review_published=True, consolidated=True, review_benchmark_floor=True,
        pr_branch=True, live_drift=[], playbook_check=True, delivery_text="",
        visual_declared=False, visual_text="",
    )
    assert r["verdict"] == r2["verdict"]
    assert r["missing"] == r2["missing"]
    assert r["passed"] == r2["passed"]


def test_triggered_no_verdict_surface_fails_closed():
    r = _eval("pytest: 42 passed", author_model="glm-5.3", visual_declared=True)
    assert "visual_review" in r["missing"], "triggered gate with no evidence must fail closed"
    assert r["verdict"] == "block"


def test_triggered_same_family_verdict_rejected():
    text = "visual_review: APPROVED\nvisual_reviewer_model: gpt-6-astra"
    r = _eval(text, author_model="gpt-6-astra", visual_declared=True, visual_text=text)
    assert "visual_review" in r["missing"], "same-family visual verdict must not credit"


def test_triggered_space_variant_key_rejected():
    text = "visual_review: APPROVED\nvisual reviewer model: gpt-6-astra"
    r = _eval(text, author_model="glm-5.3", visual_declared=True, visual_text=text)
    assert "visual_review" in r["missing"], "lax space-variant key must not credit"


def test_triggered_valid_cross_family_evidence_passes():
    text = ("pytest: 42 passed\n"
            "ci_evidence repo=o/r head=abc1234 ref=refs/heads/pr/x\n"
            "secret-scan: clean (gitleaks 8.21.2)\n"
            "pushed to origin/pr/x\n"
            "visual_review: APPROVED\n"
            "visual_reviewer_model: gpt-6-astra")
    r = _eval(text, author_model="glm-5.3", visual_declared=True, visual_text=text)
    assert "visual_review" in r["passed"], "valid visual evidence must land in passed"
    assert r["verdict"] == "pass", "full valid evidence should make the card pass"


def test_placeholder_host_is_not_valid_artifact_declaration():
    text = "visual_artifact: http://a.png"
    r = _eval(text, author_model="glm-5.3", visual_declared=True, visual_text="")
    assert "visual_review" in r["missing"], "placeholder URL must not declare a valid artefact"


def test_visual_tag_triggers_gate():
    text = "visual_review: CHANGES_REQUESTED\nvisual_reviewer_model: gpt-6-astra"
    r = _eval(text, author_model="deepseek-flash", visual_declared=True, visual_text=text)
    assert "visual_review" in r["passed"]


def test_prose_filename_does_not_trigger_gate():
    text = "This change updates the plot.png file."
    r = _eval(text, author_model="glm-5.3", visual_declared=False)
    assert "visual_review" not in r["missing"]
    assert "visual_review" not in r["passed"]


def test_family_resolves_gpt6astra_to_openai():
    assert ge.family("gpt-6-astra", TEMPLATE) == "openai"
    assert ge.family("gpt-6-astra-pro", TEMPLATE) == "openai"


def test_visual_review_allowed_verdicts():
    for verdict in ("APPROVED", "CHANGES_REQUESTED", "PARTIAL"):
        text = f"visual_review: {verdict}\nvisual_reviewer_model: gpt-6-astra"
        r = _eval(text, author_model="glm-5.3", visual_declared=True, visual_text=text)
        assert "visual_review" in r["passed"], f"verdict {verdict} should pass"


if __name__ == "__main__":
    rc = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except AssertionError as e:
                print(f"FAIL {name}: {e}")
                rc = 1
    sys.exit(rc)


# ── 2026-10-10: circuit-board / EDA tags are visual declarations ─────────────
def test_pcb_family_tags_trigger_visual_declaration():
    for tag in ("visual", "pcb", "schematic", "eda", "circuit", "layout"):
        assert ge.visual_artifact_declared("", [tag]) is True, tag
    assert ge.visual_artifact_declared("", ["backend", "ci"]) is False
