#!/usr/bin/env python3
"""Tests for configctl (managed-config desired-state controller).

Run: /usr/bin/python3 -m pytest scripts/governance/test_configctl.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIGCTL = HERE / "configctl.py"
PY = sys.executable


def _mk_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "config" / "policy").mkdir(parents=True)
    (repo / "config" / "policy" / "managed.json").write_text(json.dumps({
        "version": 1,
        "targets": {"manager.config": {"path": "~/.hermes/config.yaml", "format": "yaml"}},
        "managed_keys": {"manager.config": ["model.*", "auxiliary.**", "compression.**"]},
    }))
    (repo / "config" / "policy" / "risk.json").write_text(json.dumps({
        "version": 1,
        "high_risk_patterns": ["model.default", "auxiliary.**", "agent.**"],
        "low_risk_patterns": ["model.context_length", "compression.threshold"],
        "default_risk": "high",
    }))
    return repo


def _mk_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".hermes").mkdir(parents=True)
    (home / ".hermes" / "config.yaml").write_text(
        "model:\n  default: deepseek/deepseek-flash\n  context_length: 262144\n"
        "compression:\n  threshold: 0.35\n")
    return home


def _run(repo: Path, home: Path, *args: str):
    env = dict(os.environ, CONFIGCTL_REPO=str(repo), CONFIGCTL_HOME=str(home))
    return subprocess.run([PY, str(CONFIGCTL), *args], env=env,
                          capture_output=True, text=True)


# ── pure helpers ────────────────────────────────────────────────────────────
def _load():
    import importlib.util
    spec = importlib.util.spec_from_file_location("configctl_mod", CONFIGCTL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cc = _load()


class TestKeyMatching:
    def test_star_within_segment(self):
        assert cc.key_matches("model.*", "model.default")
        assert not cc.key_matches("model.*", "model.a.b")

    def test_double_star_spans_segments(self):
        assert cc.key_matches("auxiliary.**", "auxiliary.compression.model")
        assert cc.key_matches("**", "anything.at.all")

    def test_exact(self):
        assert cc.key_matches("compression.threshold", "compression.threshold")
        assert not cc.key_matches("compression.threshold", "compression.target_ratio")


class TestManaged:
    def test_deny_patterns_block_secrets(self):
        managed = {"deny_patterns": ["**api_key**", "**token**"],
                   "managed_keys": {"t": ["auxiliary.**"]}}
        assert not cc.is_managed(managed, "t", "auxiliary.vision.api_key")
        assert not cc.is_managed(managed, "t", "auxiliary.x.token")
        assert cc.is_managed(managed, "t", "auxiliary.vision.model")


class TestRisk:
    def test_low_wins(self):
        risk = {"high_risk_patterns": ["model.*"], "low_risk_patterns": ["model.context_length"],
                "default_risk": "high"}
        assert cc.classify_risk(risk, "t", "model.context_length") == "low"
        assert cc.classify_risk(risk, "t", "model.default") == "high"

    def test_default_high(self):
        assert cc.classify_risk({"default_risk": "high"}, "t", "whatever.key") == "high"


class TestPaths:
    def test_get_set_roundtrip(self):
        doc = {}
        cc.set_path(doc, "a.b.c", 7)
        assert doc == {"a": {"b": {"c": 7}}}
        assert cc.get_path(doc, "a.b.c") == 7
        assert cc.get_path(doc, "a.b.missing") is None


# ── end-to-end ──────────────────────────────────────────────────────────────
class TestEndToEnd:
    def test_propose_apply_drift_revert(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)

        # drift before any desired-state: none
        assert _run(repo, home, "drift").returncode == 0

        # propose a low-risk change
        r = _run(repo, home, "propose", "--target", "manager.config",
                 "--key", "model.context_length", "--value", "1000000",
                 "--actor", "test", "--reason", "unit")
        assert r.returncode == 0, r.stderr

        # drift now detects live != desired
        d = _run(repo, home, "drift")
        assert d.returncode == 1 and "model.context_length" in d.stdout

        # apply makes live == desired
        assert _run(repo, home, "apply").returncode == 0
        assert _run(repo, home, "drift").returncode == 0
        assert "1000000" in (home / ".hermes" / "config.yaml").read_text()

        # revert after an out-of-band edit
        cfg = home / ".hermes" / "config.yaml"
        cfg.write_text(cfg.read_text().replace("1000000", "5"))
        assert _run(repo, home, "revert", "--target", "manager.config",
                    "--key", "model.context_length").returncode == 0
        assert "1000000" in cfg.read_text()

        # ledger records provenance
        ledger = (repo / "config" / "changes.jsonl").read_text()
        assert '"op": "propose"' in ledger and '"op": "revert"' in ledger

    def test_unmanaged_key_refused(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "propose", "--target", "manager.config",
                 "--key", "secrets.api_key", "--value", "x",
                 "--actor", "t", "--reason", "t")
        assert r.returncode == 2

    def test_high_risk_adopt_refused_without_force(self, tmp_path):
        repo, home = _mk_repo(tmp_path), _mk_home(tmp_path)
        r = _run(repo, home, "adopt", "--target", "manager.config",
                 "--key", "model.default", "--actor", "t", "--reason", "t")
        assert r.returncode == 3
        r2 = _run(repo, home, "adopt", "--target", "manager.config",
                  "--key", "model.default", "--actor", "t", "--reason", "t", "--force")
        assert r2.returncode == 0
