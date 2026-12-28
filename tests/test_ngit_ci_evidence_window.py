#!/usr/bin/env python3
"""Regression tests for the ngit CI evidence window (card t_7c503759).

What went wrong (2026-09-19, reproduced 2026-09-22): the ci_evidence gate ran
`ngit_ci_evidence.py <repo> --commit <head> ...` with no `--limit`, and the tool
defaulted to 100 relay events. A busy relay streams kind-9842 NEWEST-FIRST
across every repository, so a repo whose own results are older than the newest
100 events of the firehose became invisible: the gate read "no results"
(exit 4) and blocked a card that was in fact green. Measured at the time:
136 events scanned, zero for tollgate-module-basic-go, while the same query at
-l 400 returned its own results.

Fixes pinned here:
  1. DEFAULT_LIMIT is deep enough to survive a saturated relay (>= 400).
  2. The commit is qualified SERVER-SIDE (`-t c=<sha>`), so the window no longer
     depends on firehose depth; if a relay ignores the filter, the unqualified
     scan is kept as a fallback so the tool is never LESS sensitive than before.
  3. The repo identifier is accepted as a bare repo-id AND as owner/name
     (the gate/heuristics and humans both write it either way).

No network access: the relay call is monkeypatched.
"""
import importlib.util
import os
from pathlib import Path

import pytest

DEFAULT_PATH = (Path(__file__).resolve().parents[1]
                / "scripts" / "governance" / "ngit_ci_evidence.py")


def _load(path=None):
    p = Path(os.environ.get("NGIT_CI_EVIDENCE_PATH") or path or DEFAULT_PATH)
    if not p.exists():
        pytest.skip("ngit_ci_evidence.py not found at %s" % p)
    spec = importlib.util.spec_from_file_location("ngit_ci_evidence_under_test", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _event(repo_id, commit="f" * 40):
    """Minimal kind-9842 shape: an `a` 30617 coordinate plus the commit tag."""
    return {
        "id": "e" * 64,
        "kind": 9842,
        "tags": [["a", "30617:%s:%s" % ("0" * 64, repo_id)],
                 ["c", commit],
                 ["w", ".ngit/act/workflows/test.yml"]],
        "created_at": 1,
    }


def test_default_limit_survives_a_saturated_relay():
    ev = _load()
    assert ev.DEFAULT_LIMIT >= 400, (
        "DEFAULT_LIMIT=%d is too small: a busy relay's newest-first stream "
        "hides a quiet repo's older kind-9842 results" % ev.DEFAULT_LIMIT)


def test_parser_default_is_the_module_default():
    ev = _load()
    args = ev.build_parser().parse_args(["tollgate-module-basic-go"])
    assert args.limit == ev.DEFAULT_LIMIT


def test_bare_repo_id_matches():
    ev = _load()
    assert ev.repo_matches(_event("tollgate-module-basic-go"),
                           "tollgate-module-basic-go")


def test_owner_name_form_matches_the_bare_coordinate():
    ev = _load()
    assert ev.repo_matches(
        _event("tollgate-module-basic-go"),
        "OpenTollGate/tollgate-module-basic-go"), (
            "owner/name identifier did not match the bare repo-id coordinate")


def test_other_repo_does_not_match():
    ev = _load()
    assert not ev.repo_matches(_event("armada"), "tollgate-module-basic-go")
    assert not ev.repo_matches(_event("armada"),
                               "OpenTollGate/tollgate-module-basic-go")


def test_commit_is_qualified_server_side(monkeypatch):
    ev = _load()
    seen = []

    class _Proc:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(ev.subprocess, "run", fake_run)
    ev._nak_req(["wss://relay.example"], 400, 5, commit="a" * 40)
    assert seen, "no nak call made"
    assert ["-t", "c=%s" % ("a" * 40)] == seen[0][seen[0].index("-t"):seen[0].index("-t") + 2]
    assert "-l" in seen[0] and seen[0][seen[0].index("-l") + 1] == "400"


def test_fetch_events_falls_back_to_unqualified_scan():
    ev = _load()
    calls = []

    def fake_nak(relays, limit, timeout, commit=None):
        calls.append(commit)
        if commit:
            return [], None          # relay ignored the #c filter
        return [{"id": "x"}], None

    ev._nak_req = fake_nak
    events, err = ev.fetch_events(["wss://relay.example"], 400, 5, commit="a" * 40)
    assert err is None and events == [{"id": "x"}]
    assert calls == ["a" * 40, None], (
        "expected a qualified scan then an unqualified fallback, got %r" % calls)


def test_fetch_events_keeps_qualified_result_without_a_second_call():
    ev = _load()
    calls = []

    def fake_nak(relays, limit, timeout, commit=None):
        calls.append(commit)
        return [{"id": "x"}], None

    ev._nak_req = fake_nak
    events, _ = ev.fetch_events(["wss://relay.example"], 400, 5, commit="a" * 40)
    assert events == [{"id": "x"}] and calls == ["a" * 40]


# -- nak resolution (2026-10-08): ci_evidence failed closed fleet-wide because
# `nak` lives at ~/.local/bin, off the systemd/cron PATH, and shutil.which
# returned None. The resolver must fall back to the known per-user locations.

def test_nak_bin_prefers_path(monkeypatch):
    ev = _load()
    monkeypatch.setattr(ev.shutil, "which", lambda name: "/usr/bin/nak")
    assert ev._nak_bin() == "/usr/bin/nak"


def test_nak_bin_falls_back_to_per_user_install(tmp_path, monkeypatch):
    ev = _load()
    fake = tmp_path / "nak"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setattr(ev.shutil, "which", lambda name: None)
    monkeypatch.setattr(ev, "_NAK_CANDIDATES", (str(fake),))
    assert ev._nak_bin() == str(fake)


def test_nak_bin_none_when_absent(tmp_path, monkeypatch):
    ev = _load()
    monkeypatch.setattr(ev.shutil, "which", lambda name: None)
    monkeypatch.setattr(ev, "_NAK_CANDIDATES", (str(tmp_path / "nope"),))
    assert ev._nak_bin() is None
