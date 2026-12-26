import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
AGENT = ROOT / "state/opencode/agents/spatial.md"
SKILL = ROOT / "state/manager/skills/devops/visual-consultant/SKILL.md"


def _frontmatter(path):
    text = path.read_text()
    assert text.startswith("---\n"), f"{path} has no frontmatter"
    return yaml.safe_load(text.split("---", 2)[1])


def test_spatial_agent_exists_and_is_a_subagent():
    fm = _frontmatter(AGENT)
    assert fm["mode"] == "subagent"
    assert "spatial" in fm["description"].lower()


def test_spatial_agent_pins_a_concrete_served_id_not_a_tier_alias():
    fm = _frontmatter(AGENT)
    model = fm["model"]
    assert not model.startswith("zaiproxy/tier/"), model
    assert "/" in model and model.split("/", 1)[1]
    slug = model.split("/", 1)[1]
    sys.path.insert(0, str(ROOT / "scripts/engine"))
    import flat_router

    assert slug in flat_router.PROVIDER_MODELS["openai_codex"], slug


def test_manager_escalation_rule_is_documented():
    text = SKILL.read_text()
    low = text.lower()
    assert "escalat" in low
    assert "spatial" in low
    assert "must not emit" in low or "never emit" in low or "must never emit" in low
    assert "gpt-6-astra" in text


def test_visual_consultant_skill_is_actually_deployed():
    role = (ROOT / "roles/15-quality-gates/tasks/main.yml").read_text()
    assert "devops/visual-consultant" in role, (
        "the skill lives in the repo but no role deploys it; the manager would "
        "keep an unmanaged hand-placed copy"
    )
    # The manager resolves skills from its PROFILE dir, which shadows the global
    # copy, so the role must deploy there too.
    assert "profiles/manager/skills/devops/visual-consultant" in role
