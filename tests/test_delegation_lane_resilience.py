#!/usr/bin/env python3
"""Tests for the delegation-lane RESILIENCE guard.

History: this guard originally converged a cross-family ``fallback_providers``
chain under the delegation pin (t_147fbb26). 2026-10-11
(pr/market-router-consolidation) the delegation lane became MARKET-ROUTED: the
policy's ``primary.model`` is ``tier/delegation`` and the chain must be EMPTY —
the market router does failover (class_fallback), so a static chain is now drift.

The tests below cover the new market-routed invariant AND keep coverage of the
legacy chain path (still supported for any concrete-pin policy).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import delegation_lane_resilience as dlr  # type: ignore

POLICY = json.loads(
    (REPO / "state" / "fleet" / "delegation_policy.json").read_text())
FAM = dlr.families()
SPEC = POLICY["profiles"]["manager"]

# The committed manager shape after market routing: a tier alias, no chain.
HEAD = """model:
  default: deepseek/deepseek-flash
  provider: zai
  base_url: http://localhost:9099
  context_length: 1048576
delegation:
  model: tier/delegation
  provider: zai
  base_url: http://localhost:9099
  api_key: ''
  max_concurrent_children: 6
"""
CLEAN = HEAD + "fallback_providers: []\n"
STATIC_CHAIN = HEAD + """fallback_providers:
  - model: tencent/hy4-preview
    provider: zai
    base_url: http://localhost:9099
  - model: kimi-k2.7-code
    provider: zai
    base_url: http://localhost:9099
  - model: glm-5.2
    provider: zai
    base_url: http://localhost:9099
"""

# A legacy concrete-pin policy (still honoured by the code) for chain coverage.
LEGACY_SPEC = {
    "author_family": "deepseek",
    "primary": {"model": "glm-5.2", "provider": "zai",
                "base_url": "http://localhost:9099", "family": "zhipu"},
    "fallback_providers": [
        {"model": "tencent/hy4-preview", "provider": "zai", "base_url": "http://localhost:9099"},
        {"model": "kimi-k2.7-code", "provider": "zai", "base_url": "http://localhost:9099"},
        {"model": "glm-5.2", "provider": "zai", "base_url": "http://localhost:9099"},
    ],
    "require_cross_family_first": True,
    "min_distinct_non_author_families": 2,
}
LEGACY_HEAD = HEAD.replace("tier/delegation", "glm-5.2")


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(REPO / "scripts" / "fleet" /
                                              "delegation_lane_resilience.py"), *args],
                          capture_output=True, text=True)


# --------------------------------------------------------------------------- #
# family resolution
# --------------------------------------------------------------------------- #
def test_family_resolution_uses_gates_table_and_fails_closed():
    assert dlr.model_family("glm-5.3", FAM) == "zhipu"
    assert dlr.model_family("glm-5.2", FAM) == "zhipu"
    assert dlr.model_family("tencent/hy4-preview", FAM) == "tencent"
    assert dlr.model_family("kimi-k2.7-code", FAM) == "moonshot"
    assert dlr.model_family("deepseek/deepseek-flash", FAM) == "deepseek"
    # an id no family claims resolves to "" — never to a match
    assert dlr.model_family("no-such-model-xyz", FAM) == ""
    assert dlr.model_family("", FAM) == ""
    # a tier alias resolves to no family (market-routed)
    assert dlr.model_family("tier/delegation", FAM) == ""


# --------------------------------------------------------------------------- #
# market-routed policy: empty chain is CLEAN, a static chain is DRIFT
# --------------------------------------------------------------------------- #
def test_market_routed_doc_is_clean():
    res = dlr.evaluate_text(CLEAN, SPEC, FAM)
    assert res["problems"] == [], res["problems"]
    assert res["status"] == "ok"


def test_inline_empty_sequence_is_clean():
    res = dlr.evaluate_text(HEAD + "fallback_providers: []\n", SPEC, FAM)
    assert res["problems"] == [], res["problems"]


def test_absent_chain_is_clean():
    res = dlr.evaluate_text(HEAD, SPEC, FAM)
    assert res["problems"] == [], res["problems"]


def test_static_chain_under_market_routed_policy_is_drift():
    res = dlr.evaluate_text(STATIC_CHAIN, SPEC, FAM)
    assert res["status"] == "drift"
    assert any("market-routed (wants 0)" in p for p in res["problems"]), res["problems"]


def test_wrong_pin_under_market_routed_policy_is_drift():
    text = STATIC_CHAIN.replace("model: tier/delegation", "model: glm-5.2")
    res = dlr.evaluate_text(text, SPEC, FAM)
    assert any("delegation.model is 'glm-5.2'" in p for p in res["problems"]), res["problems"]


# --------------------------------------------------------------------------- #
# legacy concrete-pin chain path (still supported)
# --------------------------------------------------------------------------- #
def test_legacy_full_chain_is_clean():
    body = STATIC_CHAIN.split("fallback_providers:\n", 1)[1]
    res = dlr.evaluate_text(LEGACY_HEAD + "fallback_providers:\n" + body, LEGACY_SPEC, FAM)
    assert res["problems"] == [], res["problems"]


def test_legacy_chain_less_pin_is_drift():
    res = dlr.evaluate_text(LEGACY_HEAD, LEGACY_SPEC, FAM)
    assert any("has 0 entries" in p for p in res["problems"]), res["problems"]
    assert any("single point of failure" in p for p in res["problems"])


# --------------------------------------------------------------------------- #
# reader safety
# --------------------------------------------------------------------------- #
def test_nested_decoy_is_not_read_as_the_pin():
    text = HEAD + """  extra_body:
    model: glm-5.3
"""
    assert dlr.parse_yaml_block(text, "delegation")["model"] == "tier/delegation"


def test_flow_style_delegation_block_is_refused():
    text = "delegation: {model: glm-5.3}\n"
    res = dlr.evaluate_text(text, SPEC, FAM)
    assert res["status"] == "unparsable" and res["problems"]


def test_non_empty_flow_sequence_is_refused_not_rewritten():
    text = HEAD + "fallback_providers: [{model: glm-5.2, provider: zai}]\n"
    res = dlr.evaluate_text(text, SPEC, FAM)
    assert any("inline flow sequence" in p for p in res["problems"]), res["problems"]


# --------------------------------------------------------------------------- #
# rendering — clears a static chain, idempotent, preserves other lines
# --------------------------------------------------------------------------- #
def test_render_clears_a_static_chain():
    once = dlr.render_for_spec(STATIC_CHAIN, SPEC)
    assert "fallback_providers: []" in once
    assert "tencent/hy4-preview" not in once
    # every unrelated pre-existing line survives byte-for-byte
    for line in HEAD.splitlines():
        assert line in once.splitlines(), line


def test_render_is_idempotent():
    once = dlr.render_for_spec(STATIC_CHAIN, SPEC)
    twice = dlr.render_for_spec(once, SPEC)
    assert once == twice


def test_rendered_text_self_checks_clean():
    for src in (HEAD, CLEAN, STATIC_CHAIN):
        res = dlr.evaluate_text(dlr.render_for_spec(src, SPEC), SPEC, FAM)
        assert res["problems"] == [], res["problems"]


# --------------------------------------------------------------------------- #
# the committed policy document
# --------------------------------------------------------------------------- #
def test_policy_is_market_routed_and_declares_its_evidence():
    assert SPEC["author_family"] == "deepseek"
    assert SPEC["market_routed"] is True
    assert SPEC["primary"]["model"] == "tier/delegation"
    assert SPEC["primary"]["provider"] == "zai"
    assert not (SPEC.get("fallback_providers") or []), SPEC.get("fallback_providers")
    ev = SPEC["evidence"]
    assert "market" in json.dumps(ev).lower()
    assert "503" in json.dumps(ev)
    assert "deepseek" in json.dumps(ev).lower()


def test_role15_installs_the_policy_and_applier():
    tasks = (REPO / "roles" / "15-quality-gates" / "tasks" / "main.yml").read_text()
    assert "delegation_policy.json" in tasks
    assert "delegation_lane_resilience.py" in tasks, "applier is not deployed by role 15"
    assert "--apply" in tasks


def test_manifest_declares_the_sanitized_twin_relationship():
    manifest = json.loads((REPO / "state" / "fleet" / "managed_files.json").read_text())
    ids = {e.get("id") for e in manifest.get("out_of_scope") or []}
    assert "manager-config-twin" in ids
    entry = next(e for e in manifest["out_of_scope"] if e["id"] == "manager-config-twin")
    assert entry.get("owner") and entry.get("reason")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_cli_check_passes_on_the_committed_twin():
    r = _run("--check", "--file", "state/manager/config.sanitized.yaml")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK" in r.stdout


def test_cli_check_green_on_a_market_routed_doc(tmp_path):
    good = tmp_path / "config.yaml"
    good.write_text(CLEAN)
    r = _run("--check", "--file", str(good))
    assert r.returncode == 0, r.stdout + r.stderr


def test_cli_check_red_on_a_static_chain_document(tmp_path):
    bad = tmp_path / "config.yaml"
    bad.write_text(STATIC_CHAIN)
    r = _run("--check", "--file", str(bad))
    assert r.returncode == 1
    assert "market-routed (wants 0)" in r.stdout


def test_cli_probe_reports_the_primary_lane_only():
    r = _run("--check", "--probe", "--json")
    doc = json.loads(r.stdout)
    lanes = [e["requested"] for e in doc["probe"]["manager"]]
    assert lanes == ["tier/delegation"], lanes


def test_cli_apply_refuses_a_config_that_cannot_converge(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    (root / "profiles").mkdir(parents=True)
    out = dlr.apply_policy(root, POLICY, "test-t147fbb26")
    assert out["changed"] == []
    assert any("no config at" in p for p in out["problems"])


def test_cli_apply_converges_a_sandbox_profile_then_is_a_no_op(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    cfg = root / "profiles" / "manager" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(STATIC_CHAIN)
    monkeypatch.setattr(dlr, "HOME", tmp_path)
    first = dlr.apply_policy(root, POLICY, "test-t147fbb26")
    assert first["changed"] == ["manager"], first["problems"]
    assert Path(first["backups"]["manager"]).is_file()
    assert "fallback_providers: []" in cfg.read_text()
    assert not dlr.evaluate_text(cfg.read_text(), SPEC, FAM)["problems"]
    second = dlr.apply_policy(root, POLICY, "test-t147fbb26")
    assert second["changed"] == [] and second["unchanged"] == ["manager"]
