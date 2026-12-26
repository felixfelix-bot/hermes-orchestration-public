#!/usr/bin/env python3
"""Tests for the delegation-family guard + applier (AGENTS.md D-128 §4, kanban t_3a5dfa5b).

The trap under test: ``delegate_task`` children inherit the parent model unless
``delegation.model`` pins a lane (tools/delegate_tool.py::_resolve_delegation_credentials),
so a profile whose effective delegation lane is its OWN family runs every
delegated child in the author's family — a *delegated* review can then never
return a different-family APPROVED.

This test suite reads the canonical delegation policy file
``state/fleet/delegation_policy.json`` (the same single source of truth used by
the lane-resilience applier). After the 2026-09-30 collapse, the manager profile's
delegation primary is ``glm-5.2`` (zhipu), which is cross-family to the
profile's own ``deepseek`` family. The historical family-guard policy file
``delegation_family_policy.json`` (a second source of truth for the same pin)
was folded into the canonical file; see the reconciliation note in the commit
that landed this branch.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "governance"))
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import gate_engine as ge  # type: ignore
import reviewer_family_check as rfc  # type: ignore
import delegation_family_apply as dfa  # type: ignore

GATES = {"families": json.loads(
    (REPO / "scripts" / "governance" / "gates.default.json").read_text())["families"]}
POLICY = json.loads((REPO / "state" / "fleet" / "delegation_policy.json").read_text())
# 2026-10-11 (pr/market-router-consolidation): the LIVE policy is market-routed
# (primary tier/delegation, no chain), so the pin-family trap and the
# live-session evidence checks below are exercised against a LEGACY
# concrete-pin spec — a shape the code still honours for any policy WITHOUT
# ``market_routed: true``.
LEGACY_MANAGER = {
    "author_family": "deepseek",
    "primary": {"model": "glm-5.2", "provider": "zai",
                "base_url": "http://localhost:9099", "family": "zhipu"},
    "fallback_providers": [],
}
MANAGER_POLICY = {"profiles": {"manager": LEGACY_MANAGER}}

SAME_FAMILY_CFG = """model:
  default: deepseek/deepseek-flash
  provider: zai
  context_length: 1048576
delegation:
  model: deepseek-flash
  provider: zai
  base_url: http://localhost:9099
  api_key: ''
  max_concurrent_children: 6
"""


def _root(tmp_path: Path) -> Path:
    """A hermetic HERMES root: profiles + bot/gates.json."""
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bot" / "gates.json").write_text(json.dumps(GATES))
    return tmp_path


def _profile(root: Path, name: str, body: str) -> Path:
    d = root / "profiles" / name
    d.mkdir(parents=True, exist_ok=True)
    cfg = d / "config.yaml"
    cfg.write_text(body)
    return cfg


def _sessions(root: Path, name: str, rows: list[tuple[str, str, float]]) -> Path:
    """rows: (session_id, model, started_at)."""
    db = root / "profiles" / name / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, "
                 "model TEXT, started_at REAL, model_config TEXT)")
    conn.executemany(
        "INSERT INTO sessions (id, source, model, started_at, model_config) "
        "VALUES (?, 'subagent', ?, ?, ?)",
        [(sid, model, ts, json.dumps({"_delegate_from": "parent"})) for sid, model, ts in rows])
    conn.commit()
    conn.close()
    return db


def _kanban_child(root: Path, name: str, sid: str, model: str, started: float,
                  parent: str = "parent") -> None:
    """A delegated child that Hermes recorded with source='kanban' (observed live)."""
    conn = sqlite3.connect(root / "profiles" / name / "state.db")
    conn.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, source TEXT, "
                 "model TEXT, started_at REAL, model_config TEXT)")
    conn.execute("INSERT INTO sessions (id, source, model, started_at, model_config) "
                 "VALUES (?, 'kanban', ?, ?, ?)",
                 (sid, model, started, json.dumps({"_delegate_from": parent})))
    conn.commit()
    conn.close()


# --------------------------------------------------------------------------- #
# parsing / editing
# --------------------------------------------------------------------------- #
def test_parse_yaml_block_reads_delegation_without_yaml():
    blocks = ge.parse_yaml_block(SAME_FAMILY_CFG, "delegation")
    assert blocks["model"] == "deepseek-flash"
    assert blocks["base_url"] == "http://localhost:9099"
    assert blocks["api_key"] == ""            # quotes stripped
    assert ge.parse_yaml_block(SAME_FAMILY_CFG, "model")["default"] == "deepseek/deepseek-flash"
    assert ge.parse_yaml_block("model:\n  default: x\n", "delegation") == {}


def test_parse_yaml_block_ignores_nested_keys_and_flow_style():
    nested = ("delegation:\n  extra_body:\n    model: decoy\n  model: glm-5.2\n"
              "  request_overrides:\n    model: decoy2\n")
    assert ge.parse_yaml_block(nested, "delegation") == {"model": "glm-5.2"}
    assert ge.parse_yaml_block("delegation: { model: glm-5.2 }\n", "delegation") == {}
    # A mapping key with nested children is not a scalar; an explicitly empty
    # scalar still is.
    assert ge.parse_yaml_block("delegation:\n  api_key: ''\n  extra:\n    x: 1\n", "delegation") \
        == {"api_key": ""}


def test_set_block_key_never_edits_a_nested_decoy():
    """BLOCKER 1 regression: a nested extra_body.model was rewritten, not the pin."""
    decoy = ("delegation:\n  extra_body:\n    model: deepseek-flash\n"
             "  model: glm-5.2\n")
    out, did = dfa.set_block_key(decoy, "delegation", "model", "kimi-k3")
    assert did and out == ("delegation:\n  extra_body:\n    model: deepseek-flash\n"
                           "  model: kimi-k3\n")
    assert dfa.parse_yaml_block(decoy, "delegation")["model"] == "glm-5.2"


def test_set_block_key_preserves_an_inline_comment():
    out, did = dfa.set_block_key("delegation:\n  model: deepseek-flash  # the pin\n",
                                 "delegation", "model", "glm-5.2")
    assert did and out == "delegation:\n  model: glm-5.2  # the pin\n"


def test_set_block_key_refuses_flow_style_instead_of_guessing():
    try:
        dfa.set_block_key("delegation: { model: deepseek-flash }\n", "delegation", "model", "glm-5.2")
    except dfa.BlockError:
        return
    raise AssertionError("a flow-style block must be refused, not edited")


def test_yaml_ambiguous_values_are_quoted():
    """A bare `no`/`1.0` would be re-typed by YAML (bool/float), not a model id."""
    assert dfa._yaml_scalar("no") == "'no'"
    assert dfa._yaml_scalar("1.0") == "'1.0'"
    assert dfa._yaml_scalar("glm-5.2") == "glm-5.2"


def test_duplicate_block_keys_detects_a_corrupt_write():
    assert dfa.duplicate_block_keys("delegation:\n  model: a\n  model: b\n", "delegation") == ["model"]
    assert dfa.duplicate_block_keys("delegation:\n  model: a\n  provider: zai\n", "delegation") == []


def test_policy_model_check_accepts_a_same_family_sibling():
    """Legacy concrete-pin policy: the exact pin (or a same-family sibling) is ok."""
    assert dfa._model_ok("glm-5.2", LEGACY_MANAGER, GATES, ge)
    assert not dfa._model_ok("deepseek-flash", LEGACY_MANAGER, GATES, ge)


def test_market_routed_policy_only_accepts_the_tier_alias():
    """A market-routed policy accepts ONLY the tier alias, not a concrete pin."""
    live = POLICY["profiles"]["manager"]
    assert dfa._model_ok("tier/delegation", live, GATES, ge)
    assert not dfa._model_ok("glm-5.2", live, GATES, ge)
    assert not dfa._model_ok("deepseek-flash", live, GATES, ge)


def test_market_routed_spec_skips_the_pin_family_trap(tmp_path):
    """With market_routed, the router picks the family per request, so a concrete
    same-family pin is flagged as a MODEL mismatch, not a family trap."""
    root = _root(tmp_path)
    _profile(root, "manager", SAME_FAMILY_CFG)
    live_policy = {"profiles": {"manager": POLICY["profiles"]["manager"]}}
    report = dfa.evaluate(root, live_policy, ge)
    assert report["profiles"]["manager"]["market_routed"] is True
    # flagged (wrong pin), but NOT via the family-equality trap
    assert report["problems"]
    assert not any("== own family" in p for p in report["problems"])


def test_absent_profile_is_not_a_deploy_blocker(tmp_path):
    """Role 15 runs on hosts with no manager profile: absent must not exit 1."""
    root = _root(tmp_path)
    report = dfa.evaluate(root, MANAGER_POLICY, ge)
    assert report["problems"] == []                           # nothing in scope to converge
    assert report["profiles"]["manager"]["status"] == "missing_config"


def test_apply_skips_an_absent_profile_without_failing(tmp_path):
    root = _root(tmp_path)
    out = dfa.apply_policy(root, MANAGER_POLICY, ge, "test")
    assert out["changed"] == [] and out["problems"] == []


def test_set_block_key_is_idempotent_and_preserves_every_other_line():
    text = SAME_FAMILY_CFG + "skills:\n  inline_shell: false\n"
    changed, did = dfa.set_block_key(text, "delegation", "model", "glm-5.2")
    assert did is True
    assert "  model: glm-5.2\n" in changed
    assert "max_concurrent_children: 6" in changed
    assert changed.endswith("skills:\n  inline_shell: false\n")
    again, did2 = dfa.set_block_key(changed, "delegation", "model", "glm-5.2")
    assert did2 is False and again == changed       # converging twice is a no-op


def test_set_block_key_inserts_missing_key_inside_the_block():
    text = "delegation:\n  max_iterations: 150\nskills: {}\n"
    out, did = dfa.set_block_key(text, "delegation", "model", "glm-5.2")
    assert did and out == "delegation:\n  max_iterations: 150\n  model: glm-5.2\nskills: {}\n"


def test_effective_family_reports_inheritance_when_unpinned():
    _, fam, inherited = dfa.effective_family(ge, GATES, "deepseek/deepseek-flash", "")
    assert (fam, inherited) == ("deepseek", True)    # no pin -> child = parent model


# --------------------------------------------------------------------------- #
# structural check (config)
# --------------------------------------------------------------------------- #
def test_same_family_pin_is_flagged(tmp_path):
    root = _root(tmp_path)
    _profile(root, "manager", SAME_FAMILY_CFG)
    report = dfa.evaluate(root, MANAGER_POLICY, ge)
    assert report["problems"], "a deepseek pin on a deepseek profile must be a problem"
    assert any("delegation lane family 'deepseek' == own family 'deepseek'" in p
               for p in report["problems"])
    assert report["profiles"]["manager"]["effective_family"] == "deepseek"


def test_unpinned_profile_is_also_flagged(tmp_path):
    """Clearing the pin is NOT a fix: children then inherit the parent model."""
    root = _root(tmp_path)
    _profile(root, "manager", "model:\n  default: deepseek/deepseek-flash\ndelegation:\n"
                              "  provider: zai\n")
    report = dfa.evaluate(root, MANAGER_POLICY, ge)
    assert any("no delegation.model pin" in p for p in report["problems"])


def test_cross_family_pin_is_clean(tmp_path):
    root = _root(tmp_path)
    _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    report = dfa.evaluate(root, MANAGER_POLICY, ge)
    assert report["problems"] == [], report["problems"]


# --------------------------------------------------------------------------- #
# evidence from live session rows
# --------------------------------------------------------------------------- #
def test_all_same_family_rows_are_reported_as_evidence(tmp_path):
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _sessions(root, "manager", [("20260928_092547_622cc9", "deepseek-flash", now - 60),
                                ("20260928_095124_f8ff65", "deepseek-flash", now - 30)])
    os.utime(cfg, (now - 3600, now - 3600))     # config written before those rows
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    ev = report["profiles"]["manager"]["session_rows_since_config"]
    assert ev["total"] == 2 and ev["by_family"] == {"deepseek": 2}
    assert any("EVIDENCE 2/2" in p for p in report["problems"]), report["problems"]


def test_cross_family_rows_satisfy_the_evidence_check(tmp_path):
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _sessions(root, "manager", [("20260928_140000_aaaa", "glm-5.2", now - 60),
                                ("20260928_140100_bbbb", "glm-5.2", now - 30)])
    os.utime(cfg, (now - 3600, now - 3600))
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    assert report["problems"] == [], report["problems"]


def test_rows_older_than_the_config_are_not_evidence(tmp_path):
    """The 102 stale deepseek rows must not haunt the profile after the repoint."""
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _sessions(root, "manager", [("old_1", "deepseek-flash", now - 90000),
                                ("old_2", "deepseek-flash", now - 80000)])
    os.utime(cfg, (now - 60, now - 60))         # config written after those rows
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    assert report["problems"] == [], report["problems"]


def test_child_row_with_kanban_source_is_still_evidence(tmp_path):
    """Live row 20260928_140942_5f6a4e: a delegated child recorded source='kanban'."""
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _kanban_child(root, "manager", "20260928_140942_5f6a4e", "glm-5.2", now - 30)
    os.utime(cfg, (now - 3600, now - 3600))
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    got = ge.family("glm-5.2", GATES)
    assert report["profiles"]["manager"]["session_rows_since_config"]["by_family"] == {got: 1}


def test_kanban_source_rows_alone_raise_the_evidence_problem(tmp_path):
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _kanban_child(root, "manager", "c1", "deepseek-flash", now - 60)
    _kanban_child(root, "manager", "c2", "deepseek-flash", now - 30)
    os.utime(cfg, (now - 3600, now - 3600))
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    assert any("EVIDENCE 2/2" in p for p in report["problems"]), report["problems"]


def test_unknown_model_row_is_not_cross_family_evidence(tmp_path):
    """BLOCKER 3 regression: one NULL-model child row flipped the check green."""
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _kanban_child(root, "manager", "c1", "deepseek-flash", now - 60)
    _kanban_child(root, "manager", "c2", "", now - 30)
    os.utime(cfg, (now - 3600, now - 3600))
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    ev = report["profiles"]["manager"]["session_rows_since_config"]
    assert ev["by_family"] == {"deepseek": 1, "unknown": 1}
    assert ev["cross_family_rows"] == 0
    assert any("no cross-family child" in p for p in report["problems"]), report["problems"]


def test_one_cross_family_row_alongside_same_family_rows_is_accepted(tmp_path):
    """Mixed history after a repoint: the presence of a cross-family child is the
    proof the pin took effect (the old rows predate the config only when the DB
    window is respected; here the config is older, so the mix must pass)."""
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG.replace("model: deepseek-flash", "model: glm-5.2"))
    now = time.time()
    _kanban_child(root, "manager", "c1", "deepseek-flash", now - 60)
    _kanban_child(root, "manager", "c2", "glm-5.2", now - 30)
    os.utime(cfg, (now - 3600, now - 3600))
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES, now=now)
    assert report["problems"] == [], report["problems"]
    assert report["profiles"]["manager"]["session_rows_since_config"]["cross_family_rows"] == 1


def test_absent_profile_is_not_drift(tmp_path):
    """Role 15 runs this check fleet-wide; an absent profile must not fail it."""
    root = _root(tmp_path)
    report = rfc.evaluate_delegation(MANAGER_POLICY, root / "profiles", GATES)
    assert report["problems"] == []
    assert report["profiles"]["manager"]["status"] == "missing_config"


# --------------------------------------------------------------------------- #
# live convergence (subprocess: the real CLI a role/operator runs)
# --------------------------------------------------------------------------- #
def test_apply_converges_the_pin_and_is_idempotent(tmp_path):
    root = _root(tmp_path)
    cfg = _profile(root, "manager", SAME_FAMILY_CFG)
    env = dict(os.environ, HERMES_HOME=str(root), HOME=str(tmp_path))
    script = str(REPO / "scripts" / "fleet" / "delegation_family_apply.py")

    red = subprocess.run([sys.executable, script, "--check", "--json"],
                         capture_output=True, text=True, env=env)
    assert red.returncode == 1, red.stdout + red.stderr
    assert "policy wants 'tier/delegation'" in red.stdout

    first = subprocess.run([sys.executable, script, "--apply", "--json"],
                           capture_output=True, text=True, env=env)
    assert first.returncode == 0, first.stdout + first.stderr
    payload = json.loads(first.stdout)
    assert payload["changed"] == ["manager"]
    assert Path(payload["backups"]["manager"]).is_file()
    text = cfg.read_text()
    assert "  model: tier/delegation\n" in text
    assert "  provider: zai\n" in text
    assert "max_concurrent_children: 6" in text          # untouched sibling key survives

    second = subprocess.run([sys.executable, script, "--apply", "--json"],
                            capture_output=True, text=True, env=env)
    assert json.loads(second.stdout)["unchanged"] == ["manager"]
    green = subprocess.run([sys.executable, script, "--check"], capture_output=True, text=True, env=env)
    assert green.returncode == 0, green.stdout + green.stderr

# --------------------------------------------------------------------------- #
# deploy contract: POLICY_NAME must name the file role 15 actually deploys
# --------------------------------------------------------------------------- #
def test_policy_name_matches_the_file_role15_deploys():
    """The applier/guard ``POLICY_NAME`` must name the repo file role 15 ships.

    Regression guard for commit ``196b93a2`` (a mislabeled ``docs(plan)`` commit
    that clobbered this guard's code): it re-applied the reverted ``d4553894``
    change onto a pre-``b21a01a1`` base, so both modules went back to looking for
    ``delegation_family_policy.json`` while the repo (and role 15) only ship
    ``state/fleet/delegation_policy.json``. Role 15 then aborted at ``Converge
    delegation lane families`` and the family-guard cron failed for a month.
    Binding the constant to the deploy source makes a silent rename regression
    impossible.
    """
    src = REPO / "state" / "fleet" / "delegation_policy.json"
    assert src.is_file(), f"role-15 deploy source is missing: {src}"
    assert dfa.POLICY_NAME == src.name, dfa.POLICY_NAME
    assert rfc.POLICY_NAME == src.name, rfc.POLICY_NAME
    # The two consumers must never drift apart from each other.
    assert dfa.POLICY_NAME == rfc.POLICY_NAME


def test_role15_copies_the_policy_the_constants_name():
    """Role 15 must copy exactly the policy file the constants point at.

    Binds the constants to the actual Ansible call site: if the role's ``src`` or
    deployed ``dest`` basename ever diverges from ``POLICY_NAME``, this fails in
    CI instead of aborting a fleet-wide deploy.
    """
    role_task = (REPO / "roles" / "15-quality-gates" / "tasks" / "main.yml").read_text()
    srcs = re.findall(r'src:\s*"\{\{\s*repo_dir\s*\}\}/state/fleet/([^"]+)"', role_task)
    dests = re.findall(r'dest:\s*"\{\{\s*bot_dir\s*\}\}/([^"]+)"', role_task)
    assert dfa.POLICY_NAME in srcs, f"{dfa.POLICY_NAME!r} not among role-15 srcs {srcs}"
    assert dfa.POLICY_NAME in dests, f"{dfa.POLICY_NAME!r} not among role-15 dests {dests}"

