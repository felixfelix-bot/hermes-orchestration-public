"""Offline regression tests, including actual Git merge conflicts."""
import importlib.util
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "state/manager/scripts/balloon-pr-review-next.py"


@pytest.fixture
def selector():
    spec = importlib.util.spec_from_file_location("selector", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def repo(tmp_path, selector):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True).strip()
    git("init", "-b", "master")
    git("config", "user.email", "operator@example.com")
    git("config", "user.name", "Fixture")
    (tmp_path / "README.md").write_text("base\n")
    git("add", ".")
    git("commit", "-m", "base")
    git("checkout", "-b", "topic")
    (tmp_path / "README.md").write_text("topic\n")
    git("commit", "-am", "topic")
    git("update-ref", "refs/pr/102", "HEAD")
    git("checkout", "master")
    (tmp_path / "README.md").write_text("master\n")
    git("commit", "-am", "master")
    git("update-ref", "refs/remotes/github/master", "HEAD")
    selector.WORKTREE = str(tmp_path)
    return git


def classify(selector, number):
    # Exercise the old signature for RED and the pinned-base signature for GREEN.
    import inspect
    if "master" in inspect.signature(selector.classify).parameters:
        return selector.classify(number, selector.master_sha())
    return selector.classify(number)


def test_real_diverged_conflict_is_not_clean(selector, repo):
    result = classify(selector, 102)
    assert result["clean_merge"] is False


def test_real_clean_and_missing_refs(selector, repo, tmp_path):
    repo("checkout", "-b", "clean")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/note.md").write_text("note\n")
    repo("add", ".")
    repo("commit", "-m", "docs")
    repo("update-ref", "refs/pr/103", "HEAD")
    assert classify(selector, 103)["clean_merge"] is True
    assert classify(selector, 999)["error"] == "ref-not-fetched"
    repo("update-ref", "refs/pr/104", "master")
    assert classify(selector, 104)["error"] == "empty-diff-vs-master"


@pytest.mark.parametrize("rc", [2, 128, -9])
def test_merge_probe_errors_are_unknown(selector, repo, monkeypatch, rc):
    real_git = selector.git
    def git(*args):
        if args[0] == "merge-tree":
            return SimpleNamespace(returncode=rc, stdout="", stderr="probe failed")
        return real_git(*args)
    monkeypatch.setattr(selector, "git", git)
    result = classify(selector, 102)
    assert result.get("clean_merge") is None
    assert result.get("error") == f"merge-probe-failed:{rc}"


def test_fetch_master_explicitly_before_prs(selector, monkeypatch):
    calls = []
    def sh(*args):
        calls.append(args)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(selector, "sh", sh)
    assert selector.fetch_refs()
    assert len(calls) == 2
    assert "+refs/heads/master:refs/remotes/github/master" in calls[0]
    assert "+refs/pull/*/head:refs/pr/*" in calls[1]


def test_failed_master_fetch_stops(selector, monkeypatch):
    calls = []
    def sh(*args):
        calls.append(args)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(selector, "sh", sh)
    assert not selector.fetch_refs()
    assert len(calls) == 1
    assert "+refs/heads/master:refs/remotes/github/master" in calls[0]


def setup_main(selector, monkeypatch):
    monkeypatch.setattr(selector, "quota_ok", lambda: True)
    monkeypatch.setattr(selector, "pending_numbers", lambda: [1, 2, 3, 4])
    monkeypatch.setattr(selector.os.path, "exists", lambda _: False)
    monkeypatch.setattr(selector, "fetch_refs", lambda: True)


def test_main_pins_base_once_and_reports_actual_unselected(selector, monkeypatch, capsys):
    setup_main(selector, monkeypatch)
    bases = []
    def master_sha():
        bases.append("a" * 40)
        return bases[-1]
    monkeypatch.setattr(selector, "master_sha", master_sha)
    def candidate(n, *base):
        assert base == ("a" * 40,), "classification must receive pinned base"
        return dict(number=n, sha="b" * 40, kind="docs-only", clean_merge=n != 1,
                    root_violations=[], deleted=0, files=1, paths=["README.md"])
    monkeypatch.setattr(selector, "classify", candidate)
    assert selector.main() == 0
    assert len(bases) == 1
    text = capsys.readouterr().out
    assert "NOT in this batch (leave for later): 1" in text
    assert "Remaining pending after this batch: 1" in text


def test_missing_master_stops_triage(selector, monkeypatch, capsys):
    setup_main(selector, monkeypatch)
    monkeypatch.setattr(selector, "master_sha", lambda: "")
    called = []
    monkeypatch.setattr(selector, "classify", lambda *args: called.append(args) or {"error": "bad", "number": 1})
    selector.main()
    assert not called
    assert "master" in capsys.readouterr().out


@pytest.mark.parametrize("stop", ["quota", "pending", "done", "fetch"])
def test_main_early_exits(selector, monkeypatch, stop):
    setup_main(selector, monkeypatch)
    if stop == "quota":
        monkeypatch.setattr(selector, "quota_ok", lambda: False)
    elif stop == "pending":
        monkeypatch.setattr(selector, "pending_numbers", lambda: [])
    elif stop == "done":
        monkeypatch.setattr(selector.os.path, "exists", lambda _: True)
    else:
        monkeypatch.setattr(selector, "fetch_refs", lambda: False)
    assert selector.main() == 0


def test_ledger_and_gate(selector, tmp_path, monkeypatch):
    selector.LEDGER = str(tmp_path / "ledger")
    assert selector.pending_numbers() == []
    Path(selector.LEDGER).write_text("header\n| #12 | a | b | c | d | e | pending |\n| #13 | a | b | c | d | e | reviewed |\n| #bad | a | b | c | d | e | pending |\n| #14 | short |\n")
    assert selector.pending_numbers() == [12]
    monkeypatch.setattr(selector, "sh", lambda *a: SimpleNamespace(returncode=0))
    assert selector.quota_ok()


def test_error_candidate_is_explicit(selector, monkeypatch, capsys):
    setup_main(selector, monkeypatch)
    monkeypatch.setattr(selector, "master_sha", lambda: "a" * 40)
    monkeypatch.setattr(selector, "classify", lambda *a: {"number": a[0], "error": "merge-probe-failed:128"})
    selector.main()
    assert "TRIAGE ERROR merge-probe-failed:128" in capsys.readouterr().out
