"""On-box local inference is RETIRED (2026-10-12, pr/retire-local-inference).

No tier falls back to a local model, the manager must never run on an
underpowered on-box model, and role 05 stops/masks the ollama service by
default. This replaces the old "local lane is wired" assertions.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_flat_router_has_no_local_lane():
    s = (ROOT / "scripts/engine/flat_router.py").read_text()
    assert '"ollama_local"' not in s
    assert "qwen2.5-coder:3b" not in s


def test_zai_proxy_has_no_local_provider():
    s = (ROOT / "scripts/engine/zai_proxy.py").read_text()
    assert '"ollama_local"' not in s
    assert "http://127.0.0.1:11434/v1" not in s


def test_no_engine_module_references_the_local_model():
    for rel in ("scripts/engine/intelligent_key_selector.py",
                "scripts/engine/model_matrix.py",
                "scripts/engine/burn_predictor.py"):
        s = (ROOT / rel).read_text()
        assert "qwen2.5-coder:3b" not in s, f"{rel} still references the local model"


def test_manager_tier_does_not_fall_back_to_local():
    t = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())
    fb = str(t["tiers"]["tier/manager-min"].get("fallback_model") or "")
    assert "qwen2.5-coder" not in fb and "ollama_local" not in fb, fb


def test_desired_compression_fallback_is_not_the_retired_local_model():
    """The compression fallback must not point at the retired on-box lane.

    Measured 2026-11-03: both desired configs still listed
    ``qwen2.5-coder:3b`` as the compression fallback, but the local lane was
    removed on 2026-10-12. A failed primary would therefore fall back to a
    model the router cannot serve. The fallback is now the multi-lane
    ``hermes/workhorse`` alias.
    """
    for rel in ("config/desired/base/config.yaml",
                "config/desired/manager/config.yaml"):
        cfg = yaml.safe_load((ROOT / rel).read_text()) or {}
        chain = (((cfg.get("auxiliary") or {}).get("compression") or {})
                 .get("fallback_chain") or [])
        models = [str(e.get("model")) for e in chain if isinstance(e, dict)]
        assert "qwen2.5-coder:3b" not in models, (rel, models)
        assert "hermes/workhorse" in models, (rel, models)


def test_role05_retires_local_by_default_and_removes_local_secure():
    defaults = yaml.safe_load((ROOT / "roles/05-local-llm/defaults/main.yml").read_text())
    assert defaults.get("ollama_local_enabled") is False
    raw = (ROOT / "roles/05-local-llm/tasks/main.yml").read_text()
    assert "Retire on-box local LLM" in raw
    assert "local-secure" in raw  # the retire block removes it
