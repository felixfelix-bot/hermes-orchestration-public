"""Tests for scripts/fleet/visual_consult.py (argument validation + mock router)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "visual_consult.py"
spec = importlib.util.spec_from_file_location("visual_consult", SCRIPT)
vc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vc)


def test_parse_args_defaults():
    args = vc.parse_args(["x.png", "--ask", "what?"])
    assert args.paths == ["x.png"]
    assert args.ask == "what?"
    assert args.model is None   # resolved from the profile pin, never a literal
    assert args.max_tokens == vc.DEFAULT_MAX_TOKENS
    assert not args.emit_evidence


def test_validate_rejects_no_paths():
    with pytest.raises(ValueError, match="at least one"):
        vc.validate_inputs(vc.parse_args([]))


def test_validate_rejects_no_question():
    with pytest.raises(ValueError, match="question is required"):
        vc.validate_inputs(vc.parse_args(["x.png"]))


def test_validate_rejects_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError, match="missing file"):
        vc.validate_inputs(vc.parse_args([str(tmp_path / "nope.png"), "--ask", "q"]))


def test_validate_rejects_unsupported_extension(tmp_path):
    (tmp_path / "x.txt").write_text("not an image")
    with pytest.raises(ValueError, match="unsupported file type"):
        vc.validate_inputs(vc.parse_args([str(tmp_path / "x.txt"), "--ask", "q"]))


def test_validate_accepts_all_visual_extensions(tmp_path):
    for ext in (".png", ".jpg", ".jpeg", ".webp", ".svg", ".pdf"):
        (tmp_path / f"a{ext}").write_bytes(b"\x89PNG\r\n\x1a\n" if ext == ".png" else b"x")
    paths = [str(tmp_path / f"a{ext}") for ext in (".png", ".jpg")]
    resolved = vc.validate_inputs(vc.parse_args(paths + ["--ask", "q"]))
    assert len(resolved) == 2


def test_build_content_inlines_images(tmp_path):
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")
    content = vc._build_content("q?", [p])
    assert content[0] == {"type": "text", "text": "q?"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_router_refused_503_empty_candidates():
    msg = vc._router_refused(503, {"candidates_considered": []})
    assert "no lane declares this model" in msg


def test_router_refused_503_burst():
    msg = vc._router_refused(503, {"candidates_considered": ["a"]})
    assert "503" in msg


def test_extract_answer_reads_model(monkeypatch):
    body = {
        "model": "gpt-6-astra",
        "choices": [{"message": {"content": "looks good"}}]
    }
    answer, model = vc._extract_answer(body)
    assert answer == "looks good"
    assert model == "gpt-6-astra"


def test_consult_success_with_mock_router(monkeypatch, tmp_path):
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")

    def fake_post(url, payload, timeout):
        assert payload["model"] == "gpt-6-astra"
        return 200, {
            "model": "gpt-6-astra",
            "choices": [{"message": {"content": "ok"}}]
        }

    monkeypatch.setattr(vc, "_post", fake_post)
    answer, served, status, body = vc.consult(
        [p], "q?", "gpt-6-astra", 20000, 10, "http://127.0.0.1:9099")
    assert answer == "ok"
    assert served == "gpt-6-astra"


def test_consult_503_raises(monkeypatch, tmp_path):
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")

    def fake_post(url, payload, timeout):
        return 503, {"candidates_considered": [], "no_candidate_lane": True}

    monkeypatch.setattr(vc, "_post", fake_post)
    with pytest.raises(RuntimeError, match="no lane declares this model"):
        vc.consult([p], "q?", "tier/vision-plot", 20000, 10, "http://x")


def test_emit_evidence_prints_gate_lines(capsys):
    vc._emit_evidence("ok", "gpt-6-astra", [Path("/tmp/x.png")], "APPROVED")
    out = capsys.readouterr().out
    assert "visual_review: APPROVED" in out
    assert "visual_reviewer_model: gpt-6-astra" in out


def test_main_json_output(monkeypatch, tmp_path):
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")

    def fake_post(url, payload, timeout):
        return 200, {"model": "gpt-6-astra",
                     "choices": [{"message": {"content": "answer"}}]}

    monkeypatch.setattr(vc, "_post", fake_post)
    # explicit model: this test is about the JSON shape, so it must not depend
    # on whether the consultant profile happens to be deployed on this host
    rc = vc.main([str(p), "--ask", "q?", "--json", "--model", "gpt-6-astra"])
    assert rc == 0


def test_main_resolves_the_profile_pin(monkeypatch, tmp_path, capsys):
    """main() must consult the profile pin, hermetically (no live host state)."""
    prof = tmp_path / "profiles" / vc.CONSULTANT_PROFILE
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text(
        "model:\n  provider: zai\n  default: gpt-6-astra\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("VISUAL_CONSULTANT_MODEL", raising=False)
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")
    seen = {}

    def fake_post(url, payload, timeout):
        seen["model"] = payload["model"]
        return 200, {"model": "gpt-6-astra",
                     "choices": [{"message": {"content": "answer"}}]}

    monkeypatch.setattr(vc, "_post", fake_post)
    rc = vc.main([str(p), "--ask", "q?", "--json"])
    assert rc == 0
    assert seen["model"] == "gpt-6-astra", "main() did not consult the profile pin"

# ---- model resolution: the pin is read, never duplicated --------------------
# Measured 2026-10-06: the live tier file resolved `tier/vision-plot` to
# glm-4.6v, so a tier alias here would silently consult the wrong model. These
# tests pin the resolution order and pin the ABSENCE of a tier-alias default.

def test_model_resolution_order(monkeypatch, tmp_path):
    prof = tmp_path / "profiles" / vc.CONSULTANT_PROFILE
    prof.mkdir(parents=True)
    (prof / "config.yaml").write_text(
        "model:\n  provider: zai\n  default: gpt-6-astra\n  max_tokens: 20000\n",
        encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("VISUAL_CONSULTANT_MODEL", raising=False)
    assert vc.resolve_model() == "gpt-6-astra"          # from the profile pin
    monkeypatch.setenv("VISUAL_CONSULTANT_MODEL", "some-other-lane")
    assert vc.resolve_model() == "some-other-lane"      # env beats the pin
    assert vc.resolve_model("explicit-id") == "explicit-id"   # flag beats env


def test_model_resolution_fails_loudly_without_pin(monkeypatch, tmp_path):
    # hermetic: on a host where the consultant IS deployed, the real
    # ~/.hermes path would resolve, so point every candidate inside tmp_path
    monkeypatch.setattr(vc.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("HERMES_PROFILE_HOME", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty"))
    monkeypatch.delenv("VISUAL_CONSULTANT_MODEL", raising=False)
    with pytest.raises(SystemExit, match="no model resolved"):
        vc.resolve_model()


def test_no_tier_alias_default_in_source():
    src = SCRIPT.read_text(encoding="utf-8")
    assert "DEFAULT_MODEL" not in src, (
        "a module-level model default is back; the pin belongs to the profile")
    assert '"tier/' not in src and "'tier/" not in src, (
        "a tier alias default would silently downgrade the consultant")


def test_extract_answer_reads_served_model():
    answer, model = vc._extract_answer(
        {"model": "gpt-6-astra", "choices": [{"message": {"content": "ok"}}]})
    assert model == "gpt-6-astra"
    assert answer == "ok"

def test_profile_config_candidates_cover_the_profile_scoped_home(monkeypatch, tmp_path):
    """The real fleet trap: HERMES_HOME points at the profile dir.

    A manager session has HERMES_HOME=~/.hermes/profiles/manager, so
    `$HERMES_HOME/profiles/<name>` is wrong even though the profile is deployed.
    """
    prof_home = tmp_path / ".hermes" / "profiles" / "manager"
    prof_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(prof_home))
    monkeypatch.delenv("HERMES_PROFILE_HOME", raising=False)
    monkeypatch.setattr(vc.Path, "home", classmethod(lambda cls: tmp_path))
    cfg_dir = tmp_path / ".hermes" / "profiles" / vc.CONSULTANT_PROFILE
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.yaml").write_text(
        "model:\n  default: gpt-6-astra\n", encoding="utf-8")
    assert vc.resolve_model() == "gpt-6-astra"


# ---- verdict extraction: derived from the answer, fail CLOSED ---------------
# Measured defect (2026-10-08): the evidence line printed a constant
# `visual_review: APPROVED` before the model's answer was parsed, so the lane
# approved every figure -- including ones the model explicitly rejected -- and
# consumers read that line as the gate verdict.

def test_parse_verdict_changes_requested_is_not_approved():
    verdict, _ = vc.parse_verdict("CHANGES_REQUESTED")
    assert verdict == vc.VERDICT_CHANGES_REQUESTED
    assert verdict != vc.VERDICT_APPROVED


def test_parse_verdict_reads_through_extra_prose():
    verdict, _ = vc.parse_verdict(
        "Verdict: CHANGES_REQUESTED\n"
        "The error bars in panel B overlap the x-axis label.")
    assert verdict == vc.VERDICT_CHANGES_REQUESTED


def test_parse_verdict_tagged_approval():
    verdict, _ = vc.parse_verdict("VERDICT: APPROVED - legend is clear.")
    assert verdict == vc.VERDICT_APPROVED


def test_parse_verdict_yes_no_phrasing():
    assert vc.parse_verdict("yes, the figure is acceptable")[0] == vc.VERDICT_APPROVED
    assert vc.parse_verdict("no - the labels collide")[0] == vc.VERDICT_CHANGES_REQUESTED


def test_parse_verdict_negated_approval_is_a_rejection():
    assert vc.parse_verdict("Not APPROVED: the axis is clipped")[0] == \
        vc.VERDICT_CHANGES_REQUESTED
    assert vc.parse_verdict("the figure is UNAPPROVED")[0] == \
        vc.VERDICT_CHANGES_REQUESTED


def test_parse_verdict_unparseable_fails_closed():
    for junk in ("", "   ", "I could not open the attachment.",
                 "It is hard to say."):
        verdict, _ = vc.parse_verdict(junk)
        assert verdict == vc.VERDICT_UNPARSED, repr(junk)
        assert verdict not in vc.ALLOWED_VERDICTS, repr(junk)


def test_parse_verdict_conflicting_signals_fail_closed():
    verdict, _ = vc.parse_verdict("APPROVED, but CHANGES_REQUESTED for panel B")
    assert verdict == vc.VERDICT_UNPARSED


def test_emit_evidence_unparsed_is_flagged_and_not_creditable(capsys):
    vc._emit_evidence("could not tell", "gpt-6-astra", [Path("/tmp/x.png")],
                      vc.VERDICT_UNPARSED)
    out = capsys.readouterr().out
    assert "visual_review: APPROVED" not in out
    assert "visual_review: UNPARSED" in out
    assert "visual_review_unparsed:" in out


def _stub_router(monkeypatch, answer):
    def fake_post(url, payload, timeout):
        return 200, {"model": "gpt-6-astra",
                     "choices": [{"message": {"content": answer}}]}
    monkeypatch.setattr(vc, "_post", fake_post)


def test_main_emits_model_verdict_not_a_constant(monkeypatch, tmp_path, capsys):
    """Headline regression: a model rejection must NOT print as APPROVED."""
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")
    _stub_router(monkeypatch, "CHANGES_REQUESTED: panel B legend overlaps the axis")
    rc = vc.main([str(p), "--ask", "q?", "--emit-evidence", "--model", "gpt-6-astra"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "visual_review: APPROVED" not in out
    assert "visual_review: CHANGES_REQUESTED" in out


def test_main_unparseable_answer_fails_closed(monkeypatch, tmp_path, capsys):
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")
    _stub_router(monkeypatch, "I cannot determine that from this image.")
    rc = vc.main([str(p), "--ask", "q?", "--emit-evidence", "--model", "gpt-6-astra"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "visual_review: APPROVED" not in out
    assert "visual_review: UNPARSED" in out


def test_main_approved_answer_still_approves(monkeypatch, tmp_path, capsys):
    p = tmp_path / "img.png"
    p.write_bytes(b"\x89PNGfake")
    _stub_router(monkeypatch, "APPROVED - no collisions, nothing clipped.")
    rc = vc.main([str(p), "--ask", "q?", "--emit-evidence", "--model", "gpt-6-astra"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "visual_review: APPROVED" in out
