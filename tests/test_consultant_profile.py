"""The astra-consultant profile (visual consultant) must be config-as-code.

Operator directive 2026-10-06 (fleet): "openai astra 6 is now available in our
hermes fleet. Please make a dedicated visual consultant that uses this language
model for its spatial reasoning skills and helps us in challenging situations."
(card t_417d8d76; the quality-gate wiring is a sibling card).

What this test pins (RED first, then implemented in role 14):

1. A ``consultant.config.yaml.j2`` template exists and renders to the profile
   config for ``astra-consultant``.
2. The render pins the CONCRETE id ``gpt-6-astra`` — never a ``tier/*`` alias. A
   stale live tier file currently resolves ``tier/vision-plot`` to ``glm-4.6v``,
   which would silently downgrade the consultant the card exists to provide.
3. provider ``zai`` on the local router ``http://localhost:9099``, a 1 MiB
   context window (spatial/figure work carries big artifacts) and a generous
   ``max_tokens`` (>= 20000: every live lane is a verbose reasoner — see
   tests/test_reviewer_profile_max_tokens.py).
4. Image input is enabled (the consultant must be able to look at
   figures/SVGs/schematics when an image is attached).
5. The role creates the profile dir + writes the config, and the role-14
   manifest (the reviewer-pool JSON the role writes to
   `~/.hermes/bot/reviewer_pool.json` — reviewer pool plus a `consultants` map)
   lists the consultant. A profile absent from that inventory is drift.
6. ``tier/visual-consultant`` exists for LATER tier-based dispatch, mirroring the
   sibling spatial tiers' shape and floors.
7. Every model the tier lists has a floor-meeting benchmark record (a candidate
   with no record is filtered out by tier resolution with no_benchmark_entry).

Notes on two deliberate resolutions of card ambiguities (documented so a cold
reviewer can judge them, not discover them):

* The card says ``image_input_mode: on``. Hermes' only valid modes are
  ``auto``/``native``/``text`` (hermes-agent/agent/image_routing.py), and an
  unknown value is coerced back to ``auto``; worse, YAML 1.1 parses the bare
  token ``on`` as boolean ``True``. So the card's INTENT — image input enabled —
  is pinned as the canonical ``auto`` (images route to the model's native vision
  when the lane supports it, i.e. exactly what an operator wants here). The test
  therefore asserts an ENABLED mode, not a literal string.
* ``gpt-6-astra-pro`` is NOT declared by any lane (503 "no lane declares this
  model"), so it may only ever appear as a tier CANDIDATE, never as a pinned
  ``model.default``. That is asserted here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
ROLE = REPO / "roles" / "14-reviewer-pool"
TEMPLATE = ROLE / "templates" / "consultant.config.yaml.j2"
TASKS = ROLE / "tasks" / "main.yml"
TIERS = REPO / "state" / "fleet" / "model_tiers.yaml"
BENCHMARKS = REPO / "state" / "fleet" / "model_benchmarks.yaml"

CONSULTANT = "astra-consultant"
CONCRETE_ID = "gpt-6-astra"
#: gpt-6-astra-pro is not declared by any lane — it may only be a tier candidate.
UNDECLARED_PRO_ID = "gpt-6-astra-pro"

MIN_MAX_TOKENS = 20000
MIN_CONTEXT = 1048576
#: The valid hermes image-routing modes; "text" means image input is OFF.
VALID_IMAGE_MODES = {"auto", "native", "text"}
ENABLED_IMAGE_MODES = {"auto", "native"}

TIER_NAME = "tier/visual-consultant"
#: The sibling spatial tiers whose shape/floors the new tier must mirror.
SIBLING_TIER = "tier/spatial-worker"
EXPECTED_CANDIDATES = [
    "gpt-6-astra-pro",
    "gpt-6-astra",
    "gpt-5.5",
    "gpt-5.6-terra",
    "glm-4.6v",
]

# Substituted directly (jinja2 is not installed for the plain pytest runner),
# mirroring tests/test_reviewer_profile_max_tokens.py.
_VARS = {
    "consultant_model": CONCRETE_ID,
    "consultant_base_url": "http://localhost:9099",
    "consultant_context_length": str(MIN_CONTEXT),
    "consultant_skills_dir": "/home/x/.hermes/profiles/manager/skills",
}


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _render() -> str:
    assert TEMPLATE.is_file(), f"missing consultant template: {TEMPLATE}"
    src = TEMPLATE.read_text(encoding="utf-8")
    out, n = re.subn(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}",
                     lambda m: _VARS.get(m.group(1), m.group(0)), src)
    assert n >= 2, f"template no longer interpolates the expected vars (n={n})"
    return out


def test_template_exists_and_renders_without_jinja_leftovers():
    text = _render()
    assert not re.search(r"\{\{|\{%", text), "template left unrendered jinja markers"
    cfg = yaml.safe_load(text)
    assert isinstance(cfg, dict) and cfg.get("model"), "rendered config has no model block"


def test_pins_concrete_astra_id_not_a_tier():
    model = yaml.safe_load(_render())["model"]
    assert model.get("default") == CONCRETE_ID, (
        "the consultant MUST pin the concrete id gpt-6-astra; a tier/* alias can "
        f"silently resolve elsewhere (got {model.get('default')!r})"
    )
    assert not str(model.get("default")).startswith("tier/")
    assert model.get("provider") == "zai"
    assert model.get("base_url") == "http://localhost:9099"


def test_context_window_and_generous_max_tokens():
    model = yaml.safe_load(_render())["model"]
    assert int(model.get("context_length") or 0) >= MIN_CONTEXT, (
        "spatial/figure work carries big artifacts; pin context_length >= 1 MiB"
    )
    mt = model.get("max_tokens")
    assert isinstance(mt, int), (
        "consultant profile must pin model.max_tokens explicitly; the gateway "
        "default (4096) truncates a verbose reasoner before it answers"
    )
    assert mt >= MIN_MAX_TOKENS, f"model.max_tokens={mt} is below the {MIN_MAX_TOKENS} floor"


def test_image_input_is_enabled():
    cfg = yaml.safe_load(_render())
    agent = cfg.get("agent") or {}
    mode = agent.get("image_input_mode")
    assert mode in VALID_IMAGE_MODES, (
        f"image_input_mode={mode!r} is not a hermes image-routing mode "
        f"(valid: {sorted(VALID_IMAGE_MODES)})"
    )
    assert mode in ENABLED_IMAGE_MODES, (
        "the visual consultant must be able to look at figures/SVGs/schematics; "
        f"image_input_mode={mode!r} disables image input"
    )


def test_environment_hint_describes_the_visual_consultant_duty():
    cfg = yaml.safe_load(_render())
    hint = str((cfg.get("agent") or {}).get("environment_hint") or "")
    assert "VISUAL CONSULTANT" in hint.upper(), "agent.environment_hint must state the duty"
    assert "spatial" in hint.lower(), "the hint must name spatial reasoning"


def test_role_creates_and_pins_the_consultant_profile():
    """Parse the ROLE (not a substring): the loop must BIND the concrete id.

    A substring check would be defeated by the comment block above the loops
    (which mentions gpt-6-astra), so this parses tasks/main.yml as YAML and
    asserts the binding that actually renders: the pin loop's item model, the
    template var sourced from it, and the manifest entry.
    """
    tasks = yaml.safe_load(TASKS.read_text(encoding="utf-8"))
    by_name = {t.get("name"): t for t in tasks if isinstance(t, dict)}

    dir_task = by_name.get("Ensure consultant profile dirs")
    assert dir_task, "role 14 needs a 'Ensure consultant profile dirs' task"
    assert any(isinstance(i, dict) and i.get("name") == CONSULTANT
               for i in (dir_task.get("loop") or [])), \
        f"the consultant dir loop must create the {CONSULTANT} profile"

    pin = next((t for n, t in by_name.items()
                if isinstance(n, str) and n.startswith("Pin consultant profiles")), None)
    assert pin, "role 14 needs a 'Pin consultant profiles' task"
    assert (pin.get("template") or {}).get("src") == "consultant.config.yaml.j2"
    pin_loop = pin.get("loop") or []
    assert any(isinstance(i, dict) and i.get("name") == CONSULTANT
               and i.get("model") == CONCRETE_ID for i in pin_loop), (
        f"the pin loop must bind {CONSULTANT} -> model {CONCRETE_ID} "
        f"(a tier/* or other id here would silently downgrade the consultant)"
    )
    assert (pin.get("vars") or {}).get("consultant_model") == "{{ item.model }}", \
        "consultant_model must be sourced from the loop item, not a literal"

    manifest = by_name.get("Write reviewer pool manifest (repo is authoritative)")
    assert manifest, "role-14 manifest task missing"
    data = json.loads((manifest.get("copy") or {}).get("content") or "")
    assert data.get("consultants", {}).get(CONSULTANT) == CONCRETE_ID, \
        "the role-14 manifest must list the consultant and its concrete pin"


def test_role_never_adds_the_consultant_to_the_reviewer_pool():
    """The consultant is a pinned-profile one-shot, not a pool reviewer.

    worker-reviewer-openai already covers pinned spatial review; adding a second
    OpenAI pool member would break the cross-family coverage guard.
    """
    tasks = yaml.safe_load(TASKS.read_text(encoding="utf-8"))
    manifest = next((t for t in tasks if isinstance(t, dict)
                     and t.get("name") == "Write reviewer pool manifest (repo is authoritative)"),
                    None)
    assert manifest, "role-14 manifest task missing"
    data = json.loads((manifest.get("copy") or {}).get("content") or "")
    assert CONSULTANT not in data.get("reviewers", []), (
        "astra-consultant must NOT be in the reviewer pool 'reviewers' list "
        "(it is a consultant one-shot, not a cross-family reviewer)"
    )
    # ... and reviewer-tier semantics stay pure: the consultant is not a tier row
    assert CONSULTANT not in data.get("tiers", {}), \
        "the consultant pin belongs in `consultants`, not in the reviewer `tiers` map"


def test_visual_consultant_tier_mirrors_the_sibling_spatial_tier():
    tiers = _load_yaml(TIERS)["tiers"]
    assert TIER_NAME in tiers, f"{TIER_NAME} missing from model_tiers.yaml"
    tier = tiers[TIER_NAME]
    sibling = tiers[SIBLING_TIER]
    for key in ("resolution", "min_context", "min_coding_class", "min_tool_use",
                "max_empty_rate"):
        assert tier.get(key) == sibling.get(key), (
            f"{TIER_NAME}.{key}={tier.get(key)!r} must mirror the sibling "
            f"{SIBLING_TIER} ({sibling.get(key)!r})"
        )
    # no invented keys relative to the sibling's shape
    assert set(tier) <= set(sibling), (
        f"{TIER_NAME} has keys the neighbours do not: {sorted(set(tier) - set(sibling))}"
    )
    assert tier.get("candidates") == EXPECTED_CANDIDATES, (
        f"{TIER_NAME}.candidates={tier.get('candidates')!r}"
    )
    assert tier.get("fallback_model") == CONCRETE_ID, (
        "fallback must be the live gpt-6-astra id (gpt-6-astra-pro is undeclared)"
    )


def _model_record(models: dict, mid: str) -> dict:
    rec = models.get(mid)
    if rec is None:
        # reported_as alias lookup (mirrors model_registry.benchmark()).
        for canonical, body in models.items():
            if mid in (body.get("reported_as") or []):
                return body
    return rec or {}


def test_every_tier_candidate_has_a_floor_meeting_benchmark_record():
    tiers = _load_yaml(TIERS)["tiers"]
    tier = tiers[TIER_NAME]
    models = _load_yaml(BENCHMARKS)["models"]
    ctx_floor = int(tier["min_context"])
    for mid in tier["candidates"]:
        rec = _model_record(models, mid)
        assert rec, f"{mid} (a {TIER_NAME} candidate) has no benchmark record"
        assert int(rec.get("context_window") or 0) >= ctx_floor, \
            f"{mid}.context_window below the tier floor {ctx_floor}"
        assert rec.get("coding_class"), f"{mid} has no coding_class"
        assert rec.get("tool_use"), f"{mid} has no tool_use"
        assert rec.get("evidence"), f"{mid} benchmark record carries no evidence"
        assert rec.get("measured") is not None, f"{mid} benchmark record carries no measured date"
        assert rec.get("reported_as"), f"{mid} must list the id forms the lanes emit"


def test_gpt_6_astra_record_lists_every_id_form_including_the_evidenced_one():
    models = _load_yaml(BENCHMARKS)["models"]
    rec = models.get(CONCRETE_ID)
    assert rec, "gpt-6-astra (the live consultant pin) has no benchmark record"
    forms = set(rec.get("reported_as") or [])
    # the bare id is what zai_proxy's identity translation emits and what the
    # router answers with (body.model == 'gpt-6-astra').
    assert CONCRETE_ID in forms, f"{CONCRETE_ID} must be in its own reported_as: {forms}"
    assert UNDECLARED_PRO_ID not in (rec.get("reported_as") or []), (
        "gpt-6-astra-pro is a DIFFERENT id and must not be listed as an alias form"
    )
