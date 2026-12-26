"""Tests for the CRED-H2/H6 credential-literal redaction in state_sync.py.

Run with:  /usr/bin/python3 -m pytest tests/test_state_sync_cred_redaction.py -v

Hermetic: synthetic live + repo trees under tmp_path, injected rule set (no
dependency on the real ~/secrets/cred-scan-rules.json), injected crontab.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "sync"))

import state_sync as ss  # noqa: E402

VAULT = "sup3r-s3cret-vault-master-2026"
NSEC = "nsec1" + "q" * 58
APIKEY = "sk-" + "a1b2c3d4e5f6g7h8i9j0"


def _rules(*pairs):
    return [{"id": rid, "literal": lit, "replacement": "RETRIEVE_FROM_VAULT",
             "literal_bytes": lit.encode()}
            for rid, lit in sorted(pairs, key=lambda p: len(p[1]), reverse=True)]


RULES = _rules(("masterpwd", VAULT), ("nsec1", NSEC), ("ROUTSTR_API_KEY", APIKEY))


def build(tmp_path, mappings, rules=RULES):
    live = tmp_path / "live"
    repo = tmp_path / "repo"
    live.mkdir(exist_ok=True)
    repo.mkdir(exist_ok=True)
    sync = ss.StateSync(repo_root=repo, live_root=live, mappings=mappings,
                        crontab_cmd=[], cred_rules=rules)
    return sync, live, repo


FILE_MAP = [{"name": "reports", "kind": "glob", "src": "~/reports",
             "patterns": ["*.md"], "dst": "state/reports"}]


# --------------------------------------------------------------------------- #
# redaction
# --------------------------------------------------------------------------- #
def test_glob_copy_redacts_every_rule(tmp_path):
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(
        f"login pw: {VAULT}\nkey: {APIKEY}\nidentity: {NSEC}\n", encoding="utf-8")
    sync, _, repo = build(tmp_path, FILE_MAP)

    actions = sync.plan(dry_run=False)
    written = (repo / "state" / "reports" / "r.md").read_text(encoding="utf-8")

    assert VAULT not in written and APIKEY not in written and NSEC not in written
    assert written.count("RETRIEVE_FROM_VAULT") == 3
    add = [a for a in actions if a["action"] == "add"][0]
    assert add["cred_hits"] == {"masterpwd": 1, "nsec1": 1, "ROUTSTR_API_KEY": 1}
    assert add["cred_remaining"] == {}
    assert add["transform"] is True


def test_redaction_always_proves_zero_remaining(tmp_path):
    """cred_remaining must be present (and empty) whenever anything was redacted."""
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(VAULT * 3, encoding="utf-8")
    sync, _, _ = build(tmp_path, FILE_MAP)
    actions = sync.plan(dry_run=True)
    add = [a for a in actions if a["action"] == "add"][0]
    assert add["cred_hits"] == {"masterpwd": 3}
    assert add["cred_remaining"] == {}


def test_dry_run_writes_nothing_and_reports_zero_post_redaction_hits(tmp_path):
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(f"{VAULT}\n", encoding="utf-8")
    sync, _, repo = build(tmp_path, FILE_MAP)

    assert sync.run_dry_run() == 0
    assert not (repo / "state" / "reports" / "r.md").exists()
    summary = sync.credential_summary(sync.plan(dry_run=True))
    assert summary["post_redaction_hits"] == 0
    assert summary["redacted_occurrences"] == 1


def test_binary_file_carrying_a_literal_is_never_copied(tmp_path):
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "blob.md").write_bytes(b"\x00\x01" + VAULT.encode())
    sync, _, repo = build(tmp_path, FILE_MAP)

    actions = sync.plan(dry_run=False)
    assert not (repo / "state" / "reports" / "blob.md").exists()
    skipped = [a for a in actions if a["action"] == "skip-cred-literal"]
    assert skipped and skipped[0]["cred_binary_hits"] == {"masterpwd": 1}


def test_clean_file_is_copied_unchanged_without_cred_keys(tmp_path):
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "clean.md").write_text("nothing to see\n", encoding="utf-8")
    sync, _, repo = build(tmp_path, FILE_MAP)

    actions = sync.plan(dry_run=False)
    assert (repo / "state" / "reports" / "clean.md").read_text() == "nothing to see\n"
    add = [a for a in actions if a["action"] == "add"][0]
    assert "cred_hits" not in add and add["transform"] is False


def test_no_rules_means_no_redaction(tmp_path):
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(f"{VAULT}\n", encoding="utf-8")
    sync, _, repo = build(tmp_path, FILE_MAP, rules=[])

    sync.plan(dry_run=False)
    assert VAULT in (repo / "state" / "reports" / "r.md").read_text(encoding="utf-8")


def test_nested_literal_is_redacted_as_a_whole(tmp_path):
    outer = "prefix-" + VAULT + "-suffix"
    rules = _rules(("outer", outer), ("masterpwd", VAULT))
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(outer, encoding="utf-8")
    sync, _, repo = build(tmp_path, FILE_MAP, rules=rules)

    sync.plan(dry_run=False)
    assert (repo / "state" / "reports" / "r.md").read_text() == "RETRIEVE_FROM_VAULT"


# --------------------------------------------------------------------------- #
# tree mapping + crontab capture
# --------------------------------------------------------------------------- #
def test_tree_mapping_redacts_nested_files(tmp_path):
    live = tmp_path / "live"
    (live / "prof" / "skills" / "a").mkdir(parents=True)
    (live / "prof" / "skills" / "a" / "SKILL.md").write_text(f"pw {VAULT}", encoding="utf-8")
    mappings = [{"name": "manager-skills", "kind": "tree",
                 "src": "~/.hermes/profiles/manager/skills", "dst": "state/manager/skills"}]
    sync = ss.StateSync(repo_root=tmp_path / "repo", live_root=tmp_path / "live",
                        mappings=[{"name": "manager-skills", "kind": "tree",
                                   "src": "~/prof/skills", "dst": "state/manager/skills"}],
                        crontab_cmd=[], cred_rules=RULES)
    (tmp_path / "repo").mkdir()
    sync.plan(dry_run=False)
    out = (tmp_path / "repo" / "state" / "manager" / "skills" / "a" / "SKILL.md").read_text()
    assert VAULT not in out and "RETRIEVE_FROM_VAULT" in out


def test_command_mapping_redacts_captured_output(tmp_path):
    mappings = [{"name": "crontab", "kind": "command",
                 "cmd": ["true"], "dst": "state/crontab.txt"}]
    sync = ss.StateSync(repo_root=tmp_path / "repo", live_root=tmp_path / "live",
                        mappings=mappings,
                        crontab_cmd=["/bin/echo", f"* * * * * secret={VAULT}"],
                        cred_rules=RULES)
    (tmp_path / "repo").mkdir()
    (tmp_path / "live").mkdir()
    sync.plan(dry_run=False)
    out = (tmp_path / "repo" / "state" / "crontab.txt").read_text()
    assert VAULT not in out and "RETRIEVE_FROM_VAULT" in out


# --------------------------------------------------------------------------- #
# commit gate
# --------------------------------------------------------------------------- #
def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def test_commit_gate_aborts_on_a_literal(tmp_path):
    sync, _, repo = build(tmp_path, FILE_MAP)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "operator@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "state" / "reports").mkdir(parents=True)
    (repo / "state" / "reports" / "sneaky.md").write_text(f"pw={VAULT}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # A file already in the repo that a future sync would have committed anyway.
    (repo / "state" / "reports" / "sneaky.md").write_text(f"pw={VAULT}\nmore\n", encoding="utf-8")
    assert sync.git_commit(1) is None
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == base
    staged = _git(repo, "diff", "--cached", "--name-only").stdout.strip()
    assert staged == "", "gate must unstage what it refused to commit"


def test_repo_literal_scan_finds_residual_hits(tmp_path):
    sync, _, repo = build(tmp_path, FILE_MAP)
    (repo / "state" / "reports").mkdir(parents=True)
    (repo / "state" / "reports" / "dirty.md").write_text(VAULT, encoding="utf-8")
    scanned, found = sync.repo_literal_scan()
    assert scanned == 1
    assert found == {"state/reports/dirty.md": {"masterpwd": 1}}


# --------------------------------------------------------------------------- #
# rule-file loading
# --------------------------------------------------------------------------- #
def test_missing_rule_file_aborts_the_sync(tmp_path):
    """Review round 1 (B1): a missing rule file must FAIL CLOSED, not degrade."""
    with pytest.raises(ss.CredRulesUnavailable) as exc:
        ss.load_credential_rules(str(tmp_path / "nope.json"))
    # round 2, finding 1: the previous `capsys ... or True` was a no-op assertion.
    assert "not found" in str(exc.value)


def test_malformed_rule_file_aborts_the_sync(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    with pytest.raises(ss.CredRulesUnavailable):
        ss.load_credential_rules(str(p))


def test_empty_rule_set_aborts_the_sync(tmp_path):
    p = tmp_path / "empty.json"
    p.write_text(json.dumps({"rules": []}), encoding="utf-8")
    with pytest.raises(ss.CredRulesUnavailable):
        ss.load_credential_rules(str(p))


def test_syncer_refuses_to_start_without_a_rule_file(tmp_path, monkeypatch):
    """The failure is fail-closed at construction: no copy can happen at all."""
    monkeypatch.setenv("HERMES_CRED_RULES", str(tmp_path / "missing.json"))
    with pytest.raises(ss.CredRulesUnavailable):
        build(tmp_path, FILE_MAP, rules=None)


def test_rule_file_round_trip_and_longest_first(tmp_path):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps({"rules": [
        {"id": "short", "literal": "aaaa"},
        {"id": "long", "literal": "aaaa-bbbb-cccc"},
    ]}), encoding="utf-8")
    rules = ss.load_credential_rules(str(p))
    assert [r["id"] for r in rules] == ["long", "short"]
    assert all(r["replacement"] == "RETRIEVE_FROM_VAULT" for r in rules)
    assert all(isinstance(r["literal_bytes"], bytes) for r in rules)


def test_env_var_selects_rule_file(tmp_path, monkeypatch):
    p = tmp_path / "env-rules.json"
    p.write_text(json.dumps({"rules": [{"id": "x", "literal": "l1t3ral-value"}]}),
                 encoding="utf-8")
    monkeypatch.setenv("HERMES_CRED_RULES", str(p))
    rules = ss.load_credential_rules()
    assert [r["id"] for r in rules] == ["x"]


# --------------------------------------------------------------------------- #
# repo-tree healing (CRED-H6) - the mirror must not stall on its own content
# --------------------------------------------------------------------------- #
def test_repo_scrub_heals_a_literal_already_in_the_tree(tmp_path):
    sync, _, repo = build(tmp_path, FILE_MAP)
    d = repo / "state" / "reports"
    d.mkdir(parents=True)
    f = d / "committed.md"
    f.write_text(f"pw={VAULT}\n", encoding="utf-8")
    f.chmod(0o640)

    results = sync.redact_repo_tree()
    assert [r["action"] for r in results] == ["redacted"]
    assert results[0]["path"] == "state/reports/committed.md"
    assert results[0]["hits"] == {"masterpwd": 1}
    assert results[0]["remaining"] == {}
    out = f.read_text(encoding="utf-8")
    assert VAULT not in out and "RETRIEVE_FROM_VAULT" in out
    assert (f.stat().st_mode & 0o777) == 0o640, "mode must be preserved"
    assert sync.repo_literal_scan() == (1, {})


def test_repo_scrub_dry_run_reports_without_writing(tmp_path):
    sync, _, repo = build(tmp_path, FILE_MAP)
    d = repo / "state" / "reports"
    d.mkdir(parents=True)
    f = d / "committed.md"
    f.write_text(VAULT, encoding="utf-8")

    results = sync.redact_repo_tree(dry_run=True)
    assert [r["action"] for r in results] == ["would-redact"]
    assert f.read_text(encoding="utf-8") == VAULT, "dry run must not write"
    s = sync.repo_scrub_summary(results)
    assert s["redacted_files"] == 0 and s["would_redact_files"] == 1
    assert s["redacted_occurrences"] == 1 and s["remaining_after"] == 0


def test_repo_scrub_ignores_clean_files_and_reports_binaries(tmp_path):
    sync, _, repo = build(tmp_path, FILE_MAP)
    d = repo / "state" / "reports"
    d.mkdir(parents=True)
    (d / "clean.md").write_text("nothing here\n", encoding="utf-8")
    blob = b"\x00\x01" + VAULT.encode()
    (d / "blob.md").write_bytes(blob)

    results = sync.redact_repo_tree()
    assert [r["action"] for r in results] == ["skip-cred-binary"], \
        "clean files are omitted from the result"
    assert (d / "blob.md").read_bytes() == blob, "binary must never be rewritten"
    assert sync.repo_scrub_summary(results)["skipped_binary_files"] == 1


def test_repo_scrub_is_a_noop_without_rules(tmp_path):
    sync, _, repo = build(tmp_path, FILE_MAP, rules=[])
    d = repo / "state" / "reports"
    d.mkdir(parents=True)
    f = d / "committed.md"
    f.write_text(VAULT, encoding="utf-8")
    assert sync.redact_repo_tree() == []
    assert f.read_text(encoding="utf-8") == VAULT


def test_sync_heals_the_tree_instead_of_being_blocked_by_the_gate(tmp_path):
    """End-to-end: a literal already committed in the mirror must not stall sync.

    Without redact_repo_tree() the literal gate in git_commit() aborts forever,
    because an unchanged file is never rewritten by the copy path.
    """
    sync, live, repo = build(tmp_path, FILE_MAP)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "operator@example.com")
    _git(repo, "config", "user.name", "t")
    d = repo / "state" / "reports"
    d.mkdir(parents=True)
    (d / "committed.md").write_text(f"pw={VAULT}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    (live / "reports").mkdir(parents=True, exist_ok=True)
    (live / "reports" / "new.md").write_text("hello\n", encoding="utf-8")

    assert sync.run_sync(commit=True) == 0
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert head != base, "sync must still commit"
    assert VAULT not in (d / "committed.md").read_text(encoding="utf-8")
    assert sync.repo_literal_scan() == (2, {})


# --------------------------------------------------------------------------- #
# partially invalid rule files (review round 2, finding 3)
#
# test_malformed_rule_file_aborts_the_sync above only covers malformed JSON.
# The loader DROPS an entry whose ``literal`` is missing / empty / null and only
# aborts when the file yields no usable rule at all, so both halves of that
# contract are pinned here: valid entries still load (a partially invalid file
# is usable, not fatal), and a file where every entry is invalid aborts through
# the empty-set check instead of running with redaction half-disabled.
# --------------------------------------------------------------------------- #
def test_partially_invalid_rule_file_loads_the_valid_entries(tmp_path):
    p = tmp_path / "partial.json"
    p.write_text(json.dumps({"rules": [
        {"id": "good", "literal": "good-literal-value"},
        {"id": "key-missing"},
        {"id": "empty", "literal": ""},
        {"id": "null", "literal": None},
        {"literal": "another-good-literal"},  # id is derived from the literal
    ]}), encoding="utf-8")

    rules = ss.load_credential_rules(str(p))

    ids = [r["id"] for r in rules]
    assert set(ids) == {"good", "another-go"}
    assert ids[0] == "another-go", "longest literal first"
    assert {r["literal"] for r in rules} == {"good-literal-value", "another-good-literal"}
    assert all(r["literal"] for r in rules), "an empty literal must never survive"
    assert all(r["replacement"] == "RETRIEVE_FROM_VAULT" for r in rules)


def test_partially_invalid_rule_file_still_redacts_what_it_loaded(tmp_path):
    """A usable rule set must stay in force end-to-end, not just at the loader."""
    p = tmp_path / "partial.json"
    p.write_text(json.dumps({"rules": [
        {"id": "masterpwd", "literal": VAULT},
        {"id": "broken", "literal": ""},
    ]}), encoding="utf-8")
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(
        f"pw={VAULT}\nkey={APIKEY}\n", encoding="utf-8")

    sync = ss.StateSync(repo_root=tmp_path / "repo", live_root=tmp_path / "live",
                        mappings=FILE_MAP, crontab_cmd=[], cred_rules_path=str(p))
    actions = sync.plan(dry_run=False)

    written = (tmp_path / "repo" / "state" / "reports" / "r.md").read_text(encoding="utf-8")
    assert VAULT not in written and "RETRIEVE_FROM_VAULT" in written
    add = [a for a in actions if a["action"] == "add"][0]
    assert add["cred_hits"] == {"masterpwd": 1}
    assert add["cred_remaining"] == {}
    # The rule the file could not express is simply absent - the run does not
    # pretend it was applied. (APIKEY has no rule in this file, so it is copied;
    # that is why a partial file is a warning-grade operator error, not a fix.)
    assert APIKEY in written


def test_all_invalid_rule_entries_abort_via_the_empty_set_check(tmp_path):
    p = tmp_path / "no-usable.json"
    p.write_text(json.dumps({"rules": [
        {"id": "a"},
        {"id": "b", "literal": ""},
        {"id": "c", "literal": None},
        {},
    ]}), encoding="utf-8")

    with pytest.raises(ss.CredRulesUnavailable) as exc:
        ss.load_credential_rules(str(p))
    assert "no usable rules" in str(exc.value)

    # and the same file cannot start a syncer either: fail-closed at construction
    with pytest.raises(ss.CredRulesUnavailable):
        ss.StateSync(repo_root=tmp_path / "repo", live_root=tmp_path / "live",
                     mappings=FILE_MAP, crontab_cmd=[], cred_rules_path=str(p))


# --------------------------------------------------------------------------- #
# CLI entry point (review round 2, finding 2)
#
# The loader and the constructor refuse to run without a usable literal set, but
# nothing pinned the REAL entry point: a caller of load_credential_rules() that
# catches CredRulesUnavailable and proceeds with cred_rules=[] would silently
# re-open the re-import path CRED-H2 closes. main() is therefore exercised as a
# subprocess (no in-process patching can hide a fallback) and its source is
# asserted to have none.
# --------------------------------------------------------------------------- #
STATE_SYNC_PY = REPO_ROOT / "scripts" / "sync" / "state_sync.py"
STATE_DB_SCAN_PY = REPO_ROOT / "scripts" / "sync" / "state_db_cred_scan.py"


def _cli(tmp_path, *args):
    """Run the real CLI against sandbox roots; return (proc, live, repo)."""
    live = tmp_path / "live"
    repo = tmp_path / "repo"
    (live / "reports").mkdir(parents=True, exist_ok=True)
    repo.mkdir(exist_ok=True)
    (live / "reports" / "r.md").write_text(f"pw={VAULT}\n", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "HERMES_CRED_RULES"}
    proc = subprocess.run(
        [sys.executable, str(STATE_SYNC_PY),
         "--repo-root", str(repo), "--live-root", str(live), *args],
        capture_output=True, text=True, env=env, cwd=str(REPO_ROOT))
    return proc, live, repo


@pytest.mark.parametrize("mode", [["--dry-run"], ["--no-commit"], ["--restore"]])
def test_cli_entry_point_refuses_to_run_without_the_rule_file(tmp_path, mode):
    """Every mode the CLI offers is gated - including the dry run and restore."""
    proc, _, repo = _cli(tmp_path, "--cred-rules", str(tmp_path / "missing.json"), *mode)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "credential rule set" in proc.stderr
    assert "refusing to run" in proc.stderr
    assert "CRED-AUDIT" not in proc.stdout, "aborted run must not reach the audit"
    assert list(repo.rglob("*")) == [], "a refused run must not write into the mirror"


def test_cli_entry_point_refuses_an_empty_rule_file(tmp_path):
    bad = tmp_path / "empty.json"
    bad.write_text(json.dumps({"rules": [{"id": "x", "literal": ""}]}), encoding="utf-8")

    proc, _, repo = _cli(tmp_path, "--cred-rules", str(bad), "--dry-run")

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "no usable rules" in proc.stderr
    assert list(repo.rglob("*")) == []


def test_cli_help_exposes_the_cred_rules_flag():
    """The flag main() reads must be reachable from the real command line."""
    proc = subprocess.run(
        [sys.executable, str(STATE_SYNC_PY), "--help"],
        capture_output=True, text=True,
        env={k: v for k, v in os.environ.items() if k != "HERMES_CRED_RULES"},
        cwd=str(REPO_ROOT))
    assert proc.returncode == 0
    assert "--cred-rules" in proc.stdout


def test_cli_main_redacts_end_to_end_with_a_rule_file(tmp_path, monkeypatch, capsys):
    """The positive direction: main() passes --cred-rules through and redacts."""
    (tmp_path / "live" / "reports").mkdir(parents=True)
    (tmp_path / "live" / "reports" / "r.md").write_text(
        f"pw={VAULT}\nkey={APIKEY}\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [
        {"id": "masterpwd", "literal": VAULT},
        {"id": "ROUTSTR_API_KEY", "literal": APIKEY},
    ]}), encoding="utf-8")
    # Hermetic: the real mapping table would walk ~/.hermes and ~/reports.
    monkeypatch.setattr(ss, "default_mappings", lambda: list(FILE_MAP))

    rc = ss.main(["--repo-root", str(repo), "--live-root", str(tmp_path / "live"),
                  "--cred-rules", str(rules), "--no-commit"])

    out = capsys.readouterr().out
    assert rc == 0
    written = (repo / "state" / "reports" / "r.md").read_text(encoding="utf-8")
    assert VAULT not in written and APIKEY not in written
    assert written.count("RETRIEVE_FROM_VAULT") == 2
    assert "post_redaction_hits=0" in out


def test_entry_point_source_has_no_silent_no_redaction_fallback():
    """Static pin: no except-handler may degrade the guard to an empty rule set.

    Behaviourally proven above (the subprocess run exits 1), but the behavioural
    test can only observe paths that exist today; this asserts the shape of the
    entry point so a future ``try: ... except Exception: cred_rules = []`` cannot
    land unnoticed.
    """
    tree = ast.parse(STATE_SYNC_PY.read_text(encoding="utf-8"))

    def name_of(node):
        return getattr(node.func, "id", getattr(node.func, "attr", ""))

    # 1. no except handler swallows the failure and carries on redaction-free
    handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]
    assert handlers, "sanity: the module has except handlers at all"
    for handler in handlers:
        for call in [n for n in ast.walk(handler) if isinstance(n, ast.Call)]:
            assert name_of(call) != "load_credential_rules", \
                "the loader must never be called where its failure can be swallowed"
            assert name_of(call) != "StateSync", \
                "an except handler must not construct a StateSync (secret fallback path)"
        for node in ast.walk(handler):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.List):
                assert node.value.elts, \
                    f"line {node.lineno}: an except handler assigns an empty list"

    # 2. redaction is only ever disabled by an explicitly injected empty set, and
    #    state_sync.py itself never injects one
    for call in [n for n in ast.walk(tree) if isinstance(n, ast.Call)]:
        for kw in call.keywords:
            if kw.arg == "cred_rules":
                assert not (isinstance(kw.value, ast.List) and not kw.value.elts), \
                    f"line {call.lineno}: state_sync.py must not inject cred_rules=[]"

    # 3. main() wires the CLI value straight through, with no override
    main_fn = next(n for n in tree.body
                   if isinstance(n, ast.FunctionDef) and n.name == "main")
    ctors = [c for c in [n for n in ast.walk(main_fn) if isinstance(n, ast.Call)]
             if name_of(c) == "StateSync"]
    assert len(ctors) == 1, "main() must construct exactly one StateSync"
    kwargs = {k.arg: k.value for k in ctors[0].keywords}
    assert "cred_rules" not in kwargs, "main() must not inject a literal set"
    passed = kwargs.get("cred_rules_path")
    assert isinstance(passed, ast.Attribute) and passed.attr == "cred_rules", \
        "main() must pass the --cred-rules value to the syncer"


def test_no_sync_module_wraps_the_loader_in_a_degrading_fallback():
    """The same invariant for every importer of the loader, not just the mirror.

    ``state_db_cred_scan.py`` (the H6 regression scanner) imports
    ``load_credential_rules`` too, and a scanner that ran without the literal set
    would report a clean scan it never performed. Both modules are pinned: a
    degradation must be impossible in *any* caller, and the guard may only be
    disabled by an explicitly injected empty set.
    """
    importers = []
    for path in sorted((REPO_ROOT / "scripts" / "sync").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))

        def name_of(node):
            return getattr(node.func, "id", getattr(node.func, "attr", ""))

        if any(name_of(c) == "load_credential_rules"
               for c in ast.walk(tree) if isinstance(c, ast.Call)):
            importers.append(path.name)

        for handler in [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]:
            for call in [n for n in ast.walk(handler) if isinstance(n, ast.Call)]:
                assert name_of(call) != "load_credential_rules", \
                    f"{path.name}:{handler.lineno}: loader called under a swallowing handler"
                assert name_of(call) != "StateSync", \
                    f"{path.name}:{handler.lineno}: StateSync built in an except handler"
            for node in ast.walk(handler):
                if isinstance(node, ast.Return) and isinstance(node.value, ast.List):
                    assert node.value.elts, f"{path.name}:{node.lineno}: except returns []"
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.List) \
                        and not node.value.elts \
                        and any(isinstance(t, ast.Name) for t in node.targets):
                    assert False, f"{path.name}:{node.lineno}: except assigns an empty list"

        for call in [n for n in ast.walk(tree) if isinstance(n, ast.Call)]:
            for kw in call.keywords:
                if kw.arg in ("cred_rules", "rules"):
                    assert not (isinstance(kw.value, ast.List) and not kw.value.elts), \
                        f"{path.name}:{call.lineno}: injects an empty rule set"

    assert sorted(importers) == ["state_db_cred_scan.py", "state_sync.py"], \
        f"this pin must cover every importer, found {importers}"


def test_state_db_scan_entry_point_aborts_without_the_rule_file(tmp_path):
    """The H6 scanner must refuse to "scan" without the literal set to scan for."""
    db = tmp_path / "empty.db"
    db.write_bytes(b"")
    proc = subprocess.run(
        [sys.executable, str(STATE_DB_SCAN_PY),
         "--rules", str(tmp_path / "missing.json"), "--db", str(db)],
        capture_output=True, text=True,
        env={k: v for k, v in os.environ.items() if k != "HERMES_CRED_RULES"},
        cwd=str(REPO_ROOT))

    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "refusing to run" in proc.stderr
    assert "# state_db_cred_scan" not in proc.stdout, \
        "an unloadable rule set must abort before any DB is opened"

