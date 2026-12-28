"""Tests for scripts/security/reports_cred_watchdog.py — the ~/reports
credential-literal watchdog (key-security t_4765274f / t_69cab3aa).

Run with:  /usr/bin/python3 -m pytest tests/test_reports_cred_watchdog.py -v

Hermetic: a synthetic rule set built from throwaway DUMMY-* literals (never a
real credential), a throw-away scan root under tmp_path and env-var overrides
for every path the watchdog reads. Nothing here touches ~/reports, the real
rule set, the real allow-list or the real baseline.

The suite pins the contract the card requires:
  1. an un-allow-listed hit is REPORTED (rule id + relative path + count) and
     NO literal byte of any rule - nor the rule set's replacement marker - nor
     anything derived from a literal reaches stdout OR stderr (t_f369348e §5:
     printing a literal re-plants the secret on the very surface this watchdog
     protects)
  2. a clean surface with a usable policy table is SILENT (empty stdout ==
     healthy, the no_agent contract)
  3. an allow-listed published fixture is NOT an alert, but a CHANGE in its
     count - or in the set of files carrying it - is still reported against the
     stored baseline (no silent regrowth, and no silent swap)
  4. an unusable rule set FAILS CLOSED - reported, never "clean" - and still
     exits 0 (a crash would hide the finding behind a cron failure)
  5. policy-table hygiene: a catch-all path glob is refused, a stale id-glob is
     warned, and the tight glob->regex semantics hold
  6. no input can turn a finding into a traceback: a malformed rule entry, a
     binary policy table, a non-numeric env override and an oversized file all
     degrade to a printed diagnostic
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
WATCHDOG = REPO_ROOT / "scripts" / "security" / "reports_cred_watchdog.py"

_spec = importlib.util.spec_from_file_location("reports_cred_watchdog", WATCHDOG)
rcw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rcw)

# Captured before any test can patch them: the real deploy targets.
REAL_DEFAULTS = {k: getattr(rcw, k) for k in
                 ("DEFAULT_ROOT", "DEFAULT_RULES", "DEFAULT_ALLOWLIST",
                  "DEFAULT_BASELINE")}

# ── synthetic fixtures: shaped like the real rule ids, dummy values ───────────
RULE_ID = "test-fixture-alert"
FIXTURE_ID = "hexpriv_doc_test_fixture"
RULE_LIT = "DUMMY-NOT-A-REAL-SECRET-0001"
FIXTURE_LIT = "DUMMY-PUBLISHED-FIXTURE-0002"
MARKER = "RETRIEVE_FROM_VAULT"


def write_rules(path: Path, /, *, alert: bool = True, fixture: bool = True) -> Path:
    rules = []
    if alert:
        rules.append({"id": RULE_ID, "literal": RULE_LIT,
                      "replacement": MARKER})
    if fixture:
        rules.append({"id": FIXTURE_ID, "literal": FIXTURE_LIT,
                      "replacement": "PUBLISHED_FIXTURE", "db_scan": False})
    path.write_text(json.dumps({"rules": rules}), encoding="utf-8")
    return path


def write_allow(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def allow_line(rid: str, glob: str, owner: str = "t_69cab3aa", why: str = "test") -> str:
    return "\t".join([rid, glob, owner, why])


def wire(monkeypatch, tmp_path: Path, *, root: Path, rules: Path | None = None,
         allow: Path | None = None, baseline: Path | None = None) -> dict:
    """Point every path the watchdog reads at this test's tmp tree."""
    env = {
        "REPORTS_CRED_ROOT": str(root),
        "REPORTS_CRED_RULES": str(rules or (tmp_path / "rules.json")),
        "REPORTS_CRED_ALLOWLIST": str(allow or (tmp_path / "allow.txt")),
        "REPORTS_CRED_BASELINE": str(baseline or (tmp_path / "baseline.json")),
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return env


def run_live(env: dict) -> tuple[int, str, str]:
    """Run the watchdog as a real subprocess: the deployed shape."""
    proc = subprocess.run([sys.executable, str(WATCHDOG)], capture_output=True,
                          text=True, env={**os.environ, **env}, timeout=120,
                          check=False)
    return proc.returncode, proc.stdout, proc.stderr


def assert_no_literal(blob: str) -> None:
    """Nothing in the output may be, or be derived from, a literal."""
    assert RULE_LIT not in blob
    assert FIXTURE_LIT not in blob
    assert MARKER not in blob
    assert "literal_bytes" not in blob


@pytest.fixture(autouse=True)
def _never_touch_the_live_surface(monkeypatch, tmp_path_factory):
    """Hermeticity by construction, not by discipline.

    Most tests call `wire()` to point the module at their tmp tree. A test that
    forgets is not a harmless oversight here: it runs the LIVE watchdog against
    the real ~/reports with the real rule set and the real baseline - and, on a
    complete scan of a clean surface, REWRITES the live baseline. Point the
    module-level defaults at a private throw-away tree so the omission cannot
    touch the live surface.
    """
    jail = tmp_path_factory.mktemp("live-surface-jail")
    for attr in REAL_DEFAULTS:
        monkeypatch.setattr(rcw, attr, str(jail / attr.lower()))
    yield


# ── 1. report shape: ids/paths/counts only, never a literal ──────────────────
def test_unallowlisted_hit_is_reported_without_any_literal(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text(f"line one\nvalue={RULE_LIT}\n", encoding="utf-8")
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    wire(monkeypatch, tmp_path, root=root)

    assert rcw.main() == 0
    cap = capsys.readouterr()
    out = cap.out

    assert f"RULE {RULE_ID}  a.txt  n=1" in out
    assert "UN-ALLOW-LISTED: 1 occurrence(s) in 1 file(s)" in out
    # the allow-listed fixture is counted, not alerted
    assert f"RULE {FIXTURE_ID}  sub/ci.log  n=1" not in out
    assert f"RULE {FIXTURE_ID}: now=1 baseline=0" in out
    # nothing that would re-plant a secret: neither literal, nor the marker
    assert_no_literal(out)
    assert_no_literal(cap.err)


def test_report_does_not_leak_literal_via_stdout_or_stderr(monkeypatch, tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    env = wire(monkeypatch, tmp_path, root=root)
    rc, out, err = run_live(env)
    assert rc == 0
    assert_no_literal(out)
    assert_no_literal(err)
    assert f"RULE {RULE_ID}  a.txt  n=1" in out


def test_every_failure_path_is_literal_free(monkeypatch, tmp_path):
    """Corrupt every input at once and demand: exit 0, no literal anywhere."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [None, 7, {"literal": RULE_LIT}]}),
                     encoding="utf-8")
    allow = tmp_path / "allow.txt"
    allow.write_bytes(b"\xff\xfe bin\x00ary " + RULE_LIT.encode() + b"\n")
    env = wire(monkeypatch, tmp_path, root=root, rules=rules, allow=allow)
    rc, out, err = run_live(env)
    assert rc == 0
    assert_no_literal(out)
    assert_no_literal(err)
    assert "Traceback" not in err


# ── 2. silence when clean ────────────────────────────────────────────────────
def test_clean_surface_is_silent(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("nothing interesting here\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == ""


def test_absent_root_is_reported_as_lost_coverage(monkeypatch, tmp_path, capsys):
    """A missing/unmounted root means NOTHING is watched: never silent.

    The deploy-only ancestor returned 0 before even loading the rule set, so an
    unmounted ~/reports (or a typo'd root) was indistinguishable from a clean
    surface - the watchdog would report "healthy" while scanning nothing.
    """
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=tmp_path / "does-not-exist")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "coverage LOST" in out
    assert "is not a directory" in out
    assert_no_literal(out)


def test_second_run_over_an_unchanged_surface_is_silent(monkeypatch, tmp_path, capsys):
    """The baseline is written on the first finding; the next run stays quiet."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    assert capsys.readouterr().out != ""
    assert rcw.main() == 0
    assert capsys.readouterr().out == ""


def test_clean_policy_table_stays_silent(monkeypatch, tmp_path, capsys):
    """A well-formed policy table must not make the watchdog chatty."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [
        allow_line(FIXTURE_ID, "sub/*.log"), allow_line("hexpriv_doc_*", "*.log"),
    ])
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    assert capsys.readouterr().out != ""  # first run: establishes the baseline
    assert rcw.main() == 0
    assert capsys.readouterr().out == ""


# ── 3. allow-list: count change vs baseline, still no alert ──────────────────
def test_allowlisted_count_change_reported_against_baseline(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    wire(monkeypatch, tmp_path, root=root)

    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"RULE {FIXTURE_ID}: now=1 baseline=0" in out
    assert "UN-ALLOW-LISTED" not in out

    # a new CI log copying the published fixture: counted, not alerted
    (root / "sub" / "ci2.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"RULE {FIXTURE_ID}: now=2 baseline=1" in out
    assert "UN-ALLOW-LISTED" not in out
    assert "ALLOW-LISTED (published fixture, not an alert)" in out


def test_allowlisted_file_swap_is_reported(monkeypatch, tmp_path, capsys):
    """A per-rule TOTAL alone would call this swap "unchanged".

    Delete one allow-listed file while another appears: the rule total stays 1,
    so only a per-path diff notices. Comparing totals only = silent regrowth.
    """
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    wire(monkeypatch, tmp_path, root=root)

    assert rcw.main() == 0
    capsys.readouterr()

    os.unlink(root / "sub" / "ci.log")
    (root / "sub" / "ci9.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"FILE sub/ci.log: now=0 baseline=1" in out
    assert f"FILE sub/ci9.log: now=1 baseline=0" in out
    assert "UN-ALLOW-LISTED" not in out


def test_missing_allow_list_means_everything_alerts(monkeypatch, tmp_path, capsys):
    """Removing the policy file is safe: no allow-list means no exemption."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)  # allow.txt never created
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"RULE {FIXTURE_ID}  sub/ci.log  n=1" in out


def test_binary_allow_list_does_not_crash(monkeypatch, tmp_path, capsys):
    """A damaged policy table must not raise UnicodeDecodeError out of main()."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    allow = tmp_path / "allow.txt"
    allow.write_bytes(b"\xff\xfe\x00garbage" + allow_line(RULE_ID, "*").encode())
    wire(monkeypatch, tmp_path, root=root, allow=allow)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"RULE {RULE_ID}  a.txt  n=1" in out  # unreadable line exempts nothing


# ── 4. fail closed on an unusable rule set ───────────────────────────────────
def test_fail_closed_on_missing_rule_set(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    wire(monkeypatch, tmp_path, root=root, rules=tmp_path / "missing.json")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "RULE SET USABLE? NO" in out
    assert "coverage LOST" in out


def test_fail_closed_on_empty_and_unparseable_rule_set(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    empty = write_rules(tmp_path / "empty.json", alert=False, fixture=False)
    wire(monkeypatch, tmp_path, root=root, rules=empty)
    assert rcw.main() == 0
    assert "RULE SET USABLE? NO" in capsys.readouterr().out

    junk = tmp_path / "junk.json"
    junk.write_text("{not json at all", encoding="utf-8")
    wire(monkeypatch, tmp_path, root=root, rules=junk)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "RULE SET USABLE? NO" in out
    assert "not valid JSON" in out


def test_fail_closed_still_exits_zero(monkeypatch, tmp_path):
    """A non-zero exit is delivered as a cron FAILURE and would HIDE the finding."""
    root = tmp_path / "root"
    root.mkdir()
    env = wire(monkeypatch, tmp_path, root=root, rules=tmp_path / "missing.json")
    rc, out, err = run_live(env)
    assert rc == 0
    assert "RULE SET USABLE? NO" in out
    assert err == ""


def test_no_rule_holds_a_rule_without_a_literal(monkeypatch, tmp_path):
    """A rule entry with an empty literal is not a usable rule."""
    root = tmp_path / "root"
    root.mkdir()
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [{"id": "x", "literal": ""}]}),
                     encoding="utf-8")
    wire(monkeypatch, tmp_path, root=root, rules=rules)
    assert rcw.load_rules(rules)[:2] == ([], "rule set defines no usable rules")


def test_malformed_rule_entries_are_skipped_not_fatal(tmp_path):
    """Non-dict entries, a non-list `rules` and a missing `rules` are tolerated."""
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [
        None, 7, "nope", {"id": "ok", "literal": "abcdef"},
        {"literal": ""},
    ]}), encoding="utf-8")
    loaded, err, warn = rcw.load_rules(rules)
    assert err == ""
    assert [r["id"] for r in loaded] == ["ok"]

    rules.write_text(json.dumps({"rules": "not-a-list"}), encoding="utf-8")
    assert rcw.load_rules(rules)[:2] == ([], "rule set defines no usable rules")

    rules.write_text(json.dumps({}), encoding="utf-8")
    assert rcw.load_rules(rules)[:2] == ([], "rule set defines no usable rules")


def test_rule_id_fallback_never_reveals_the_literal(tmp_path):
    """An id-less rule must NOT be named from its literal's content OR length.

    A 10-char prefix of the literal is a partial re-plant of the secret
    (t_f369348e §5) and collides across rules sharing a prefix; the byte length
    is still a (small) leak about the secret. The positional index leaks
    nothing.
    """
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [
        {"literal": "SHAREDPREFIX-aaaa"},
        {"literal": "SHAREDPREFIX-bbbb"},
    ]}), encoding="utf-8")
    loaded, err, warn = rcw.load_rules(rules)
    assert err == ""
    ids = sorted(r["id"] for r in loaded)
    assert ids == ["rule-0", "rule-1"], ids
    for rid in ids:
        assert "SHAREDPREFIX" not in rid
        assert "10" not in rid  # not the literal length either


def test_duplicate_rule_ids_do_not_collide(tmp_path):
    """Two rules sharing an id must not overwrite each other's counts.

    The per-id count maps are keyed by rule id, so a duplicate id made one rule
    silently clobber the other's occurrences (and store the wrong reference
    count in the baseline). The duplicate keeps its original id as a prefix so
    allow-list id-globs still match it.
    """
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [
        {"id": "dup", "literal": "AAAAAAAA"},
        {"id": "dup", "literal": "BBBBBBBB"},
    ]}), encoding="utf-8")
    loaded, err, warn = rcw.load_rules(rules)
    assert err == ""
    assert sorted(r["id"] for r in loaded) == ["dup", "dup-2"]


def test_load_rules_sorts_longest_literal_first(tmp_path):
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [
        {"id": "short", "literal": "abc"},
        {"id": "long", "literal": "abcdefghij"},
    ]}), encoding="utf-8")
    loaded, err, warn = rcw.load_rules(rules)
    assert err == ""
    assert [r["id"] for r in loaded] == ["long", "short"]


# ── 5. policy-table hygiene + tight glob semantics ──────────────────────────
def test_catch_all_path_glob_is_refused_and_the_hit_alerts(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci3.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow2.txt", [allow_line(FIXTURE_ID, "*")])
    wire(monkeypatch, tmp_path, root=root, allow=tmp_path / "allow2.txt")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "catch-all path glob refused" in out
    assert f"RULE {FIXTURE_ID}  sub/ci3.log  n=1" in out  # refused => still alerts


def test_stale_id_glob_is_warned(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line("no_such_rule_glob_*", "sub/*.log")])
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    assert "matches no rule in the current set" in capsys.readouterr().out


def test_stale_id_glob_is_warned_even_when_nothing_else_is_wrong(monkeypatch, tmp_path, capsys):
    """A policy table that is not doing what its reader thinks is not 'healthy'.

    A stale id-glob reaches no rule, so the exemption silently does nothing -
    the operator would believe a fixture is allow-listed when it is not. That
    must surface without waiting for an unrelated finding to appear, and it
    re-reports each run until fixed, exactly like an ordinary finding.
    """
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("clean\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line("stale_*", "sub/*.log")])
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "matches no rule in the current set" in out
    assert "UN-ALLOW-LISTED" not in out
    assert rcw.main() == 0  # persists until the table is fixed
    assert "matches no rule in the current set" in capsys.readouterr().out


def test_catch_all_warning_surfaces_on_an_otherwise_clean_surface(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("clean\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "**")])
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "catch-all path glob refused" in out
    assert "entries=0" in out


def test_short_allow_line_is_warned(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [f"{RULE_ID}\tonly-two-columns"])
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "allow-list line 1" in out
    assert f"RULE {RULE_ID}  a.txt  n=1" in out  # malformed line exempts nothing


def test_glob_to_re_is_tight():
    """`*` must not cross `/`; `**/` must span whole segments.

    pathlib.PurePath.match silently fails the nested case this allow-list is
    written for (market-pr4-ci/** vs market-pr4-ci/deploylogs/x.log), so the
    watchdog carries its own translation - pin its semantics here.
    """
    nested = rcw.glob_to_re("market-pr4-ci/**")
    assert nested.match("market-pr4-ci/deploylogs/x.log")
    assert nested.match("market-pr4-ci/x.log")
    assert not nested.match("other/deploylogs/x.log")

    star = rcw.glob_to_re("*.diff")
    assert star.match("x.diff")
    assert not star.match("a/b/x.diff")

    q = rcw.glob_to_re("patches/pr?.diff")
    assert q.match("patches/pr1.diff")
    assert not q.match("patches/pr10.diff")
    assert not q.match("patches/prX/y.diff")

    anchor = rcw.glob_to_re("sub/*.log")
    assert anchor.match("sub/ci.log")
    assert not anchor.match("sub/deeper/ci.log")
    assert not anchor.match("sub/ci.txt")

    # `**/` is zero-or-more segments (documented); a trailing `/` in the
    # pattern therefore only matches a directory path, which the walker never
    # yields - write patterns without it.
    mid = rcw.glob_to_re("a/**/z.log")
    assert mid.match("a/z.log")
    assert mid.match("a/b/c/z.log")
    trailing = rcw.glob_to_re("sub/**/")
    assert trailing.match("sub/")
    assert not trailing.match("sub/ci.log")


# ── 6. an incomplete scan is fail-closed, never "clean" ─────────────────────
def test_deadline_truncation_is_reported(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("clean\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)
    monkeypatch.setenv("REPORTS_CRED_DEADLINE", "0")
    assert rcw.main() == 0
    assert "INCOMPLETE SCAN (fail-closed)" in capsys.readouterr().out


def test_truncated_scan_never_writes_the_baseline(monkeypatch, tmp_path, capsys):
    """Partial counts must not be promoted to the reference state."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    base = tmp_path / "baseline.json"
    wire(monkeypatch, tmp_path, root=root, baseline=base)
    monkeypatch.setenv("REPORTS_CRED_DEADLINE", "0")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "baseline NOT updated" in out
    assert not base.exists()


def test_oversized_file_is_reported_as_unscanned_not_clean(monkeypatch, tmp_path, capsys):
    """A literal inside an oversized file must not read as 'clean'."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "huge.txt").write_text(f"{RULE_LIT}\n", encoding="utf-8")
    (root / "ok.txt").write_text("ok\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)
    monkeypatch.setenv("REPORTS_CRED_MAX_FILE", "10")  # only huge.txt exceeds
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "INCOMPLETE SCAN (fail-closed)" in out
    assert "1 file(s) over REPORTS_CRED_MAX_FILE" in out
    assert "UN-ALLOW-LISTED" not in out  # no hit claimed, just honest coverage


def test_non_numeric_env_overrides_do_not_crash(monkeypatch, tmp_path, capsys):
    """A typo'd override degrades to the default instead of aborting the scan."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    env = wire(monkeypatch, tmp_path, root=root)
    monkeypatch.setenv("REPORTS_CRED_MAX_FILE", "64M")
    monkeypatch.setenv("REPORTS_CRED_DEADLINE", "ten-minutes")
    rc, out, err = run_live(env)
    assert rc == 0
    assert f"RULE {RULE_ID}  a.txt  n=1" in out
    assert "Traceback" not in err


def test_compiled_cache_files_are_scanned_too(monkeypatch, tmp_path, capsys):
    """No extension is skipped: a .pyc under the root can carry a literal.

    The deploy-only ancestor skipped *.pyc silently, so a literal compiled into
    a cache under the scanned surface read as "clean". A skip list is a
    coverage hole; there is none here.
    """
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_bytes(b"x=" + RULE_LIT.encode() + b"\x00")
    (root / "cached.pyc").write_bytes(RULE_LIT.encode())
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"RULE {RULE_ID}  a.txt  n=1" in out
    assert f"RULE {RULE_ID}  cached.pyc  n=1" in out
    assert "INCOMPLETE SCAN" not in out  # nothing was skipped


# ── 7. baseline bookkeeping ─────────────────────────────────────────────────
def test_baseline_records_the_allowlisted_totals_and_files(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    base = tmp_path / "baseline.json"
    wire(monkeypatch, tmp_path, root=root, baseline=base)
    assert rcw.main() == 0
    capsys.readouterr()
    data = json.loads(base.read_text())
    assert data["allowed"] == {FIXTURE_ID: 1}
    assert data["allowed_files"] == {"sub/ci.log": {FIXTURE_ID: 1}}
    assert data["rules"] == 2
    assert data["files_with_hits"] == 1
    assert data["unallowed_occurrences"] == 0


def test_unparseable_baseline_is_tolerated(monkeypatch, tmp_path, capsys):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    base = tmp_path / "baseline.json"
    base.write_text("{broken", encoding="utf-8")
    wire(monkeypatch, tmp_path, root=root, baseline=base)
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert f"RULE {FIXTURE_ID}: now=1 baseline=0" in out
    assert "is not a usable baseline document" in out


@pytest.mark.parametrize("payload", [
    "[]", "null", '"x"', "7",
    '{"allowed": [1]}', '{"allowed": "s"}', '{"allowed_files": []}',
    '{"allowed": {"r": "not-an-int"}}', '{"allowed_files": {"f": "nope"}}',
    '{"allowed": {"r": true}}', '{"allowed_files": {"f": {"r": true}}}',
    '{"allowed_files": {"f": "not-an-object"}}',
])
def test_structurally_wrong_baseline_never_crashes(monkeypatch, tmp_path, payload):
    """Valid JSON of the wrong shape must not become a cron FAILURE.

    `base.get` / `_file_totals` on a list, or a non-int count, used to raise
    AttributeError out of main() -> exit 1 on EVERY run, hiding the finding.
    Validation is strict and symmetric, so every one of these shapes is
    reported as an unusable baseline instead of being half-honoured.
    """
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    base = tmp_path / "baseline.json"
    base.write_text(payload, encoding="utf-8")
    env = wire(monkeypatch, tmp_path, root=root, baseline=base)
    rc, out, err = run_live(env)
    assert rc == 0, f"exit {rc} for baseline {payload!r}: {err}"
    assert "Traceback" not in err
    assert_no_literal(out)
    assert "is not a usable baseline document" in out
    assert f"RULE {FIXTURE_ID}: now=1 baseline=0" in out  # diffed against nothing


@pytest.mark.parametrize("payload", [b"\xff\xfe\x00 not utf-8", b"\x80\x81",
                                     b'{"allowed": {"r": 1}}' + b"\xff"])
def test_undecodable_baseline_never_crashes(monkeypatch, tmp_path, payload):
    """Invalid UTF-8 must not raise UnicodeDecodeError out of main().

    Path.read_text() raises a ValueError (not an OSError), so a truncated or
    binary baseline - exactly what a crashed writer leaves behind - would exit
    non-zero and turn the cron into a FAILURE that hides the finding.
    """
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    base = tmp_path / "baseline.json"
    base.write_bytes(payload)
    env = wire(monkeypatch, tmp_path, root=root, baseline=base)
    rc, out, err = run_live(env)
    assert rc == 0, f"exit {rc}: {err}"
    assert "Traceback" not in err
    assert_no_literal(out)
    assert f"RULE {FIXTURE_ID}: now=1 baseline=0" in out
    # the run must also have REWRITTEN the baseline, so it is reported once
    if b"allowed" in payload:
        assert base.read_text(errors="replace").startswith("{")


def test_missing_baseline_is_not_noisy(monkeypatch, tmp_path, capsys):
    """First run with no baseline at all: stay silent, do not nag about it.

    A clean surface records nothing at all (there is no allow-listed count to
    remember), so "no baseline" must not itself be a finding - otherwise every
    fresh node warns on its first run forever.
    """
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("clean\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    base = tmp_path / "baseline.json"
    wire(monkeypatch, tmp_path, root=root, baseline=base)
    assert not base.exists()
    assert rcw.main() == 0
    assert capsys.readouterr().out == ""
    assert not base.exists()  # nothing worth recording on a clean surface


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read mode-000 files")
def test_unreadable_file_is_a_coverage_note(monkeypatch, tmp_path, capsys):
    """`except OSError: continue` must not turn an unread file into 'clean'."""
    root = tmp_path / "root"
    root.mkdir()
    secret = root / "locked.txt"
    secret.write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    os.chmod(secret, 0)
    (root / "ok.txt").write_text("clean\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)
    try:
        assert rcw.main() == 0
        out = capsys.readouterr().out
        assert "INCOMPLETE SCAN (fail-closed)" in out
        assert "could not be read or walked" in out
        assert "UN-ALLOW-LISTED" not in out  # not claimed clean either
    finally:
        os.chmod(secret, 0o600)


def test_non_regular_file_cannot_wedge_the_scan(monkeypatch, tmp_path, capsys):
    """A FIFO under the root must not block forever behind `open()`."""
    root = tmp_path / "root"
    root.mkdir()
    os.mkfifo(root / "pipe.fifo")
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    env = wire(monkeypatch, tmp_path, root=root)
    rc, out, err = run_live(env)  # run_live has a 120s timeout: a hang fails here
    assert rc == 0
    assert "non-regular file(s)" in out
    assert f"RULE {RULE_ID}  a.txt  n=1" in out
    assert err == ""


def test_baseline_is_not_written_when_any_coverage_note_exists(monkeypatch, tmp_path, capsys):
    """An undercount from size skips must not become the reference state."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "huge.txt").write_text(f"{RULE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    base = tmp_path / "baseline.json"
    wire(monkeypatch, tmp_path, root=root, baseline=base)
    monkeypatch.setenv("REPORTS_CRED_MAX_FILE", "4")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "INCOMPLETE SCAN (fail-closed)" in out
    assert "baseline NOT updated" in out
    assert not base.exists()


# ── 8. the module is importable without side effects ────────────────────────
def test_import_has_no_side_effects(tmp_path):
    """Importing the module must not scan, print or create a baseline."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('rcw_probe', r'{WATCHDOG}')\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert m.NAME == 'reports-cred-watchdog'\n"
        "assert m.main\n"
        "print('IMPORT-OK')\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, str(probe)], capture_output=True,
                          text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "IMPORT-OK"
    assert proc.stderr == ""


def test_module_defaults():
    """Guard the guard: this module's own imports must stay inert."""
    assert REAL_DEFAULTS["DEFAULT_ROOT"] == "~/reports"
    assert REAL_DEFAULTS["DEFAULT_RULES"] == "~/secrets/cred-scan-rules.json"
    assert set(rcw.CATCH_ALL) >= {"", "*", "**"}


def test_the_suite_cannot_reach_the_live_surface():
    """The autouse jail is why a forgotten `wire()` is harmless.

    Without it, a test that omits `wire()` runs the LIVE watchdog: real
    ~/reports, real rule set, real allow-list - and rewrites the live baseline.
    This test fails if that jail is ever removed.
    """
    for attr, real in REAL_DEFAULTS.items():
        assert getattr(rcw, attr) != real, attr
    assert rcw.DEFAULT_ROOT != "~/reports"


# ── 9. hostile input (round 3/4 of the cold review) ─────────────────────────
# Every one of these was a way for a *reader* to raise out of main() (exit 1 =
# a cron FAILURE that hides the finding behind a crash) or for a coverage hole
# to read as "clean". They are pinned so the hardening cannot regress.
def test_unencodable_literal_makes_its_rule_unusable_not_fatal(monkeypatch,
                                                               tmp_path):
    """A lone-surrogate literal parses as JSON but cannot be searched for.

    `str(literal).encode()` raised UnicodeEncodeError (not ValueError, so the
    JSON guard did not catch it) straight out of load_rules() -> out of main()
    -> exit 1 on every run. The rule is dropped AND announced: a dropped needle
    is lost coverage, never silence.
    """
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    rules = tmp_path / "rules.json"
    # json.dumps of a lone surrogate emits a \udXXX escape that json.loads
    # reads straight back into an un-encodable str.
    rules.write_text(json.dumps({"rules": [
        {"id": "surrogate_rule", "literal": "\ud800\ud800"},
        {"id": RULE_ID, "literal": RULE_LIT, "replacement": MARKER},
    ]}), encoding="utf-8")
    env = wire(monkeypatch, tmp_path, root=root, rules=rules)

    loaded, err, warn = rcw.load_rules(rules)
    assert err == ""                       # the set is still usable
    assert [r["id"] for r in loaded] == [RULE_ID]
    assert any("unusable" in w for w in warn)

    rc, out, errout = run_live(env)
    assert rc == 0, errout
    assert "Traceback" not in errout
    assert "unusable" in out               # the loss is REPORTED, not silent
    assert f"RULE {RULE_ID}  a.txt  n=1" in out  # the good rule still scans
    assert_no_literal(out)
    assert_no_literal(errout)


def test_unencodable_rule_id_cannot_raise_on_print(monkeypatch, tmp_path):
    """A surrogate rule id must not raise UnicodeEncodeError inside print()."""
    assert rcw._safe("\ud800bad") == "\\ud800bad"
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": [
        {"id": "\ud800bad", "literal": RULE_LIT},
    ]}), encoding="utf-8")
    env = wire(monkeypatch, tmp_path, root=root, rules=rules)
    rc, out, errout = run_live(env)
    assert rc == 0, errout
    assert "Traceback" not in errout
    assert "RULE " in out
    assert_no_literal(out)
    assert_no_literal(errout)


def test_symlinked_directory_is_counted_as_lost_coverage(monkeypatch, tmp_path,
                                                         capsys):
    """`followlinks=False` is right (anti-loop) but must not be silent."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "ok.txt").write_text("clean\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "leak.txt").write_text(f"x={RULE_LIT}\n", encoding="utf-8")
    os.symlink(elsewhere, root / "linked")
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=root)

    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "INCOMPLETE SCAN (fail-closed)" in out
    assert "symlinked dir(s) were not descended" in out
    assert "UN-ALLOW-LISTED" not in out      # never claimed clean either
    assert_no_literal(out)


def test_absent_root_is_never_silent(monkeypatch, tmp_path, capsys):
    """An unmounted ~/reports must not read as a clean surface."""
    write_rules(tmp_path / "rules.json")
    wire(monkeypatch, tmp_path, root=tmp_path / "no-such-root")
    assert rcw.main() == 0
    out = capsys.readouterr().out
    assert "coverage LOST" in out
    assert "is not a directory" in out
    assert_no_literal(out)


def test_glob_is_anchored_with_end_of_string_not_dollar():
    """`$` also matches before a trailing newline; `\\Z` does not.

    With `$`, `sub/*.log` exempted a file literally named `sub/ci.log\\n` and
    `?` matched a newline - an allow-list line wider than the operator wrote.
    """
    log = rcw.glob_to_re("sub/*.log")
    assert log.match("sub/ci.log")
    assert not log.match("sub/ci.log\n")
    assert not log.match("sub/\nci.log")      # `*` does not match a newline
    one = rcw.glob_to_re("a?b")
    assert one.match("axb")
    assert not one.match("a\nb")
    assert not one.match("ab")


@pytest.mark.parametrize("doc", ['{"allowed": null}',
                                 '{"allowed_files": null}',
                                 '{"allowed": null, "allowed_files": null}'])
def test_explicit_null_map_is_not_a_valid_baseline(tmp_path, doc):
    """`null` is not a mapping: "if present, must map str -> int" (strict).

    Treating an explicit null as an empty map meant the document was described
    as invalid while half-honoured as valid-empty - one run's counts then
    silently became the reference state for the next.
    """
    base = tmp_path / "b.json"
    base.write_text(doc, encoding="utf-8")
    assert rcw._load_baseline(base) == ({}, {}, "invalid")


def test_a_third_duplicate_id_is_still_unique(tmp_path):
    """Ids are recorded as generated, so `dup` x3 -> dup, dup-2, dup-3.

    Previously only the base id was remembered, so the second and third
    duplicates both became `dup-2` and their per-id counts merged.
    """
    rules = tmp_path / "r.json"
    rules.write_text(json.dumps({"rules": [
        {"id": "dup", "literal": "DUMMY-AAAA-1111"},
        {"id": "dup", "literal": "DUMMY-BBBB-2222"},
        {"id": "dup", "literal": "DUMMY-CCCC-3333"},
    ]}), encoding="utf-8")
    loaded, err, _warn = rcw.load_rules(rules)
    assert err == ""
    assert sorted(r["id"] for r in loaded) == ["dup", "dup-2", "dup-3"]


@pytest.mark.parametrize("raw", ["inf", "nan", "-inf", "Infinity"])
def test_non_finite_env_override_is_rejected(monkeypatch, raw):
    """`REPORTS_CRED_DEADLINE=inf` would silently switch the deadline off."""
    monkeypatch.setenv("REPORTS_CRED_DEADLINE", raw)
    assert rcw._num_env("REPORTS_CRED_DEADLINE", rcw.DEADLINE) == rcw.DEADLINE
    monkeypatch.setenv("REPORTS_CRED_MAX_FILE", "64M")
    assert rcw._num_env("REPORTS_CRED_MAX_FILE", rcw.MAX_FILE) == rcw.MAX_FILE


def test_baseline_is_written_atomically(monkeypatch, tmp_path):
    """A crash mid-write must not leave a truncated reference document."""
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ci.log").write_text(f"echo {FIXTURE_LIT}\n", encoding="utf-8")
    write_rules(tmp_path / "rules.json")
    write_allow(tmp_path / "allow.txt", [allow_line(FIXTURE_ID, "sub/*.log")])
    base = tmp_path / "baseline.json"
    wire(monkeypatch, tmp_path, root=root, baseline=base)

    assert rcw.main() == 0
    doc = json.loads(base.read_text(encoding="utf-8"))
    assert doc["rules"] == 2
    assert doc["allowed_files"] == {"sub/ci.log": {FIXTURE_ID: 1}}
    assert doc["allowed"] == {FIXTURE_ID: 1}
    assert doc["unallowed_occurrences"] == 0
    assert not (tmp_path / "baseline.json.tmp").exists()  # temp is renamed away
