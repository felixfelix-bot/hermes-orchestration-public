#!/usr/bin/env python3
"""Tests for the D8 opencode_go aux-drain audit tooling (kanban t_e751cf88).

Covers the two read-only probes added by the D8 audit:
  scripts/fleet/d8_oc_drain_audit.py   -> classify_consumers() (path S9)
  scripts/fleet/d8_oc_catalog_check.py -> evaluate() (path P10)

Both are the parts of the audit that a reader is asked to *believe*:
  - S9 asserts "only N executable files can consume OPENCODE_GO_API_KEY";
  - P10 asserts "the opencode CLI's default is opencode_go-servable".
If either classification is wrong, the report's enumeration is wrong and nothing
downstream catches it, because both probes only ever print to stdout.

Run: python3 -m pytest tests/test_d8_oc_drain_audit.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import d8_oc_catalog_check as cat  # noqa: E402
import d8_oc_drain_audit as aud  # noqa: E402

OC = {"glm-5.2", "glm-5.3", "kimi-k3", "kimi-k2.7-code", "deepseek/deepseek-v4-pro"}


# --------------------------------------------------------------------------
# d8_oc_drain_audit.classify_consumers — the S9 claim
# --------------------------------------------------------------------------

class TestClassifyConsumers:
    def test_executable_files_are_consumers(self):
        raw = [
            "/h/.hermes/bot/zai_proxy.py",
            "/h/.hermes/bot/src/catalog_drift_check.py",
            "/h/.hermes/profiles/manager/scripts/provider_probe.py",
        ]
        code, inert = aud.classify_consumers(raw)
        assert code == sorted(raw), "every .py consumer must be reported as a consumer"
        assert inert == []

    def test_non_executable_hits_are_not_consumers(self):
        """A key name in .env / a DB / a backup is not a dispatch path."""
        raw = [
            "/h/.hermes/profiles/manager/.env",
            "/h/.hermes/profiles/manager/auth.json",
            "/h/.hermes/bot/state.db",
            "/h/.hermes/profiles/manager/sessions/request_dump_1.json",
            "/h/.hermes/profiles/manager/.env.bak-20260905-artbot",
            "/h/.hermes/profiles/manager/state/flat-router-design.md",
        ]
        code, inert = aud.classify_consumers(raw)
        assert code == [], f"none of these can dispatch: {raw}"
        assert inert == sorted(raw)

    def test_mixed_input_splits_and_sorts(self):
        raw = [
            "/h/.env",
            "/h/z.py",
            "/h/a.py",
            "/h/state.db",
            "/h/role.yml",
        ]
        code, inert = aud.classify_consumers(raw)
        assert code == ["/h/a.py", "/h/role.yml", "/h/z.py"]  # sorted, not input order
        assert inert == ["/h/.env", "/h/state.db"]

    def test_build_noise_is_never_a_consumer(self):
        """__pycache__ and fleet_lkg are copies, not live dispatchers."""
        raw = ["/h/bot/__pycache__/zai_proxy.cpython-312.pyc",
               "/h/bot/fleet_lkg/20261012T162500Z/files/bot/zai_proxy.py"]
        code, inert = aud.classify_consumers(raw)
        assert code == [], "a snapshot/cache copy must not be reported as a live consumer"
        assert len(inert) == 2

    def test_empty_input(self):
        assert aud.classify_consumers([]) == ([], [])

    def test_negative_control_prefix_is_not_suffix_match(self):
        """A path merely ENDING in a code-looking name must not sneak through."""
        code, inert = aud.classify_consumers(["/h/notes-about-.env.py.bak"])
        assert code == [] and inert == ["/h/notes-about-.env.py.bak"]


# --------------------------------------------------------------------------
# d8_oc_catalog_check.oc_models — the fallback contract
# --------------------------------------------------------------------------

def test_fallback_model_set_matches_the_flat_lane_contract():
    """When the router cannot be imported the probe falls back to this literal
    set. It is the audit's definition of 'opencode_go can serve X' — if the flat
    router's registry changes, this test is the tripwire."""
    assert cat.FALLBACK_OC_MODELS == OC


def test_oc_models_returns_a_nonempty_set():
    assert cat.oc_models(), "the probe must always know which ids are OC-servable"


# --------------------------------------------------------------------------
# d8_oc_catalog_check.evaluate — the P10 claim
# --------------------------------------------------------------------------

def cfg(default=None, ids=(), provider=cat.PROVIDER):
    doc: dict = {"provider": {provider: {"options": {"baseURL": "http://localhost:9099/"},
                                        "models": {i: {"name": i} for i in ids}}}}
    if default is not None:
        doc["model"] = default
    return doc


class TestEvaluate:
    def test_oc_default_through_the_proxy_is_the_live_path(self):
        r = cat.evaluate(cfg("zaiproxy/glm-5.3", ["glm-5.3", "gpt-6.1-sol"]), OC)
        assert r["verdict"] == "default"
        assert r["reach"] == ["glm-5.3"]

    def test_oc_ids_in_catalog_without_oc_default_is_still_live(self):
        r = cat.evaluate(cfg("zaiproxy/gpt-6.1-sol", ["glm-5.3", "kimi-k3"]), OC)
        assert r["verdict"] == "catalog_only"
        assert r["reach"] == ["glm-5.3", "kimi-k3"]

    def test_catalog_without_any_oc_id_is_closed(self):
        r = cat.evaluate(cfg("zaiproxy/gpt-6.1-sol", ["gpt-6.1-sol", "claude-fable-5.1"]), OC)
        assert r["verdict"] == "closed"
        assert r["reach"] == []

    def test_oc_default_to_ANOTHER_provider_is_not_a_p10_default(self):
        """`routstr/glm-5.3` does not resolve through the flat router: the same
        model id costs $1.56/M there instead of the $0.001 floor, so it cannot
        reach the allowance lane. Counting it as P10 would overstate the path."""
        r = cat.evaluate(cfg("routstr/glm-5.3", ["glm-5.2"]), OC)
        assert r["verdict"] == "catalog_only", "must not be promoted to the P10 default"

    def test_bare_id_default_has_no_provider_and_is_not_a_p10_default(self):
        r = cat.evaluate(cfg("glm-5.3", ["glm-5.2"]), OC)
        assert r["verdict"] == "catalog_only"

    def test_tier_aliases_are_reported_separately(self):
        r = cat.evaluate(cfg("zaiproxy/gpt-6.1-sol",
                             ["glm-5.3", "tier/visual-consultant", "tier/vision-plot"]), OC)
        assert r["tier_aliases"] == ["tier/vision-plot", "tier/visual-consultant"]

    def test_missing_provider_block_is_closed_not_a_crash(self):
        assert cat.evaluate({}, OC)["verdict"] == "closed"

    def test_every_verdict_has_an_operator_facing_line(self):
        assert set(cat.VERDICT_LINE) == {"default", "catalog_only", "closed"}


# --------------------------------------------------------------------------
# d8_oc_drain_audit.scan_provider_selectors — the S10 claim (P11 dormancy)
# --------------------------------------------------------------------------

class TestScanProviderSelectors:
    """S10 replaces the 2026-10-15 pass's too-narrow one-level glob. The claim
    it backs is a NEGATIVE ("no config selects an opencode provider, so P11 is
    dormant"), which an eyeballed grep cannot support — hence a pure function
    with its own tests, same shape as classify_consumers()."""

    def test_flags_an_opencode_go_selector(self):
        assert aud.scan_provider_selectors("model:\n  provider: opencode-go\n") == [
            (2, "opencode-go")]

    def test_flags_the_go_alias(self):
        assert aud.scan_provider_selectors("  provider: 'go'\n") == [(1, "go")]

    def test_flags_a_dotted_model_provider_key(self):
        assert aud.scan_provider_selectors("model.provider: opencode-zen\n") == [
            (1, "opencode-zen")]

    def test_flags_an_underscore_model_provider_key(self):
        assert aud.scan_provider_selectors("model_provider: opencode-go\n") == [
            (1, "opencode-go")]

    def test_ignores_unrelated_providers(self):
        """The live configs are full of `provider: auto` / `zai` / `''`."""
        text = "  provider: auto\n  provider: zai\n  provider: ''\n  provider: piper\n"
        assert aud.scan_provider_selectors(text) == []

    def test_ignores_the_live_underscore_key_with_a_safe_value(self):
        """manager/config.yaml:571 `model_provider: zai` is a different key/value."""
        assert aud.scan_provider_selectors("  model_provider: zai\n") == []

    def test_ignores_commented_lines(self):
        """~/.hermes/.env carries commented-out `# OPENCODE_GO_BASE_URL=` lines."""
        assert aud.scan_provider_selectors("# provider: opencode-go\n") == []

    def test_does_not_match_a_lookalike_key(self):
        """`provider` must be a whole key, not a suffix of another word."""
        assert aud.scan_provider_selectors("notprovider: opencode-go\n") == []

    def test_reports_every_hit_not_just_the_first(self):
        text = "provider: opencode-go\nprovider: zen\n"
        assert aud.scan_provider_selectors(text) == [(1, "opencode-go"), (2, "zen")]


def test_oc_provider_selectors_covers_every_declared_alias():
    """The selector set must be the union of the runtime provider's aliases
    (auth.py `opencode-go`: opencode_go/go/opencode-go-sub; plugin: same) and the
    sibling `zen` family, so a config naming ANY alias is caught."""
    for alias in ("opencode-go", "opencode_go", "go", "opencode-go-sub",
                  "opencode-zen", "opencode", "opencode_zen", "zen"):
        assert alias in aud.OC_PROVIDER_SELECTORS, f"{alias} must be scanned"


# --------------------------------------------------------------------------
# End-to-end: both probes run against real fixture files (no live host needed)
# --------------------------------------------------------------------------

class TestCli:
    def test_catalog_check_reads_a_config_file_and_exits_zero(self, tmp_path, capsys):
        p = tmp_path / "opencode.json"
        p.write_text(json.dumps(cfg("zaiproxy/glm-5.3", ["glm-5.3", "kimi-k3"])))
        argv = sys.argv
        sys.argv = ["d8_oc_catalog_check.py", str(p)]
        try:
            assert cat.main() == 0
        finally:
            sys.argv = argv
        out = capsys.readouterr().out
        assert "PATH ids exposed:  ['glm-5.3', 'kimi-k3']" in out
        assert cat.VERDICT_LINE["default"] in out

    def test_catalog_check_fails_loudly_on_a_missing_file(self, tmp_path, capsys):
        argv = sys.argv
        sys.argv = ["d8_oc_catalog_check.py", str(tmp_path / "nope.json")]
        try:
            assert cat.main() == 1
        finally:
            sys.argv = argv
        assert "FAIL:" in capsys.readouterr().out

    def test_audit_is_never_collected_as_a_test_module(self):
        """pytest.ini puts scripts/fleet on testpaths; the probes must keep the
        d8_* prefix or the audit would execute on import during collection."""
        for s in ("d8_oc_drain_audit.py", "d8_oc_catalog_check.py"):
            assert not Path(s).name.startswith("test_")
            assert (ROOT / "scripts" / "fleet" / s).is_file()


@pytest.mark.parametrize("name", ["d8_oc_drain_audit.py", "d8_oc_catalog_check.py"])
def test_probes_declare_no_destructive_verbs(name):
    """The audit is read-only by contract; pin that no write/exec verb appears."""
    src = (ROOT / "scripts" / "fleet" / name).read_text()
    for banned in ("os.remove", "shutil.rmtree", "unlink(", ".write_text(",
                   "open(.*'w'", "subprocess.run([\"systemctl"):
        assert banned not in src, f"{name} must stay read-only (found {banned!r})"
