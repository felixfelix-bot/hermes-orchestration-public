"""The reviewer profiles must ship with a generous output cap.

Why (measured 2026-09-30, PR #625): every live cross-family reviewer lane is a
verbose reasoner whose VISIBLE output is its reasoning. Given the gateway's
default cap (4096) the lane spends the whole allowance deliberating and the
completion ends with `finish_reason=length` and NO verdict — six attempts
produced zero `VERDICT:` lines that way, and the fleet concluded cross-family
review was "structurally unavailable". The same lane given 20000 tokens
answered in 2 697 tokens with a complete verdict.

The capability therefore belongs in the reviewer PROFILE, not only in the
one-shot runner: any agentic reviewer (and any future caller) inherits it.
"""
import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "roles" / "14-reviewer-pool" / "templates" / "reviewer.config.yaml.j2"

# The role's template only interpolates a handful of scalar vars; substitute them
# directly so the test does not need jinja2 in the test environment (it is not
# installed for the plain `python3 -m pytest` runner).
_VARS = {
    "reviewer_model": "tier/review-glm",
    "reviewer_base_url": "http://localhost:9099",
    "reviewer_skills_dir": "/home/x/.hermes/profiles/manager/skills",
}

# The documented floor for a reasoning reviewer (hy4-tencent case, 2026-09-27):
# below this a reasoning lane returns empty content with finish_reason=length.
MIN_REVIEWER_MAX_TOKENS = 12000


def _render() -> str:
    src = TEMPLATE.read_text(encoding="utf-8")
    out, n = re.subn(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}",
                     lambda m: _VARS.get(m.group(1), m.group(0)), src)
    assert n >= 3, f"template no longer interpolates the expected vars (n={n})"
    return out


def test_template_sets_a_generous_model_max_tokens():
    cfg = yaml.safe_load(_render())
    model = cfg.get("model") or {}
    mt = model.get("max_tokens")
    assert isinstance(mt, int), (
        "reviewer profiles must pin model.max_tokens explicitly; the gateway "
        "default (4096) truncates a reasoning reviewer before it can emit a "
        f"verdict. Rendered model block: {model!r}"
    )
    assert mt >= MIN_REVIEWER_MAX_TOKENS, (
        f"model.max_tokens={mt} is below the {MIN_REVIEWER_MAX_TOKENS} floor a "
        "reasoning reviewer needs (empty content + finish_reason=length below it)"
    )


def test_template_still_pins_the_family_tier_and_lane():
    cfg = yaml.safe_load(_render())
    model = cfg.get("model") or {}
    assert model.get("default") == "tier/review-glm"
    assert model.get("provider") == "zai"
    assert model.get("base_url") == "http://localhost:9099"
    assert (cfg.get("skills") or {}).get("external_dirs")


def test_rendered_config_has_no_unrendered_jinja():
    text = _render()
    assert not re.search(r"\{\{|\{%", text), "template left unrendered jinja markers"
