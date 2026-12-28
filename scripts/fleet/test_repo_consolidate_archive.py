#!/usr/bin/env python3
"""Unit tests for repo_consolidate archive guard (tag-first delete/rewrite).

Invariant: nothing is deleted or rewritten until its tip is pinned under
refs/tags/archive/<branch>.

Run: python3 scripts/fleet/test_repo_consolidate_archive.py
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


rc = _load("repo_consolidate")


class _Rc:
    def __init__(self, code=0, out="", err=""):
        self.returncode = code
        self.stdout = out
        self.stderr = err


class _Patch:
    """Temporarily replace attributes on the loaded module."""

    def __init__(self, **kw):
        self.kw = kw
        self.saved = {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.saved[k] = getattr(rc, k)
            setattr(rc, k, v)
        return self

    def __exit__(self, *a):
        for k, v in self.saved.items():
            setattr(rc, k, v)


def test_archive_tag_name_dashes_slashes():
    assert rc.archive_tag_name("feature/x") == "refs/tags/archive/feature-x"
    assert rc.archive_tag_name("main") == "refs/tags/archive/main"


def test_guard_delete_creates_tag_when_missing():
    calls = []

    def fake_archive(owner, repo, branch, sha=None):
        calls.append((branch, sha))
        return True

    with _Patch(archive_tag_exists=lambda o, r, b, sha=None: False, archive_tag=fake_archive):
        assert rc.guard_delete("o", "r", "b", sha="deadbeef") is True
    assert calls == [("b", "deadbeef")]


def test_guard_delete_false_when_archive_fails():
    with _Patch(archive_tag_exists=lambda o, r, b, sha=None: False,
                archive_tag=lambda o, r, b, sha=None: False):
        assert rc.guard_delete("o", "r", "b") is False


def test_delete_refuses_without_tag():
    ran = []
    with _Patch(archive_tag_exists=lambda o, r, b, sha=None: False,
                archive_tag=lambda o, r, b, sha=None: False,
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.delete_remote_branch("o", "r", "b") is False
    assert ran == []  # no delete issued


def test_delete_after_archive():
    ran = []
    with _Patch(archive_tag_exists=lambda o, r, b, sha=None: False,
                archive_tag=lambda o, r, b, sha=None: True,
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.delete_remote_branch("o", "r", "b") is True
    assert any("DELETE" in " ".join(args[0]) for args in ran)


def test_delete_skips_create_when_already_tagged():
    ran = []

    def boom(*a, **k):
        raise AssertionError("should not re-tag when already archived")

    with _Patch(archive_tag_exists=lambda o, r, b, sha=None: True, archive_tag=boom,
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.delete_remote_branch("o", "r", "b") is True
    assert any("DELETE" in " ".join(args[0]) for args in ran)


def test_land_pr_archives_head_before_merge():
    seen = {}

    def fake_gh(args, paginate=False):
        if "pulls/7" in args[0]:
            return {"head": {"ref": "feature/x", "sha": "cafe"}}
        return None  # archive tag ref not found

    def fake_archive(owner, repo, branch, sha=None):
        seen["archived"] = (branch, sha)
        return True

    ran = []
    with _Patch(gh=fake_gh, archive_tag=fake_archive,
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.land_pr("o", "r", 7) is True
    assert seen["archived"] == ("feature/x", "cafe")
    assert any("merge" in " ".join(args[0]) for args in ran)


def test_land_pr_refuses_when_archive_fails():
    def fake_gh(args, paginate=False):
        if "pulls/7" in args[0]:
            return {"head": {"ref": "feature/x", "sha": "cafe"}}
        return None

    ran = []
    with _Patch(gh=fake_gh, archive_tag=lambda *a, **k: False,
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.land_pr("o", "r", 7) is False
    assert ran == []  # no merge/delete issued


def test_reap_candidates_caps_deletions():
    rows = [
        {"branch": "a", "kind": "in_default"},
        {"branch": "b", "kind": "in_default"},
        {"branch": "c", "kind": "in_default"},
        {"branch": "keep", "kind": "diverged"},
    ]
    picked, capped = rc.reap_candidates(rows, max_delete=2)
    assert picked == ["a", "b"]
    assert capped is True
    picked, capped = rc.reap_candidates(rows, max_delete=0)
    assert picked == ["a", "b", "c"]
    assert capped is False


def test_governor_scoped_run_does_not_move_fleet_gauge():
    with tempfile.TemporaryDirectory() as td:
        state = Path(td) / "repo_consolidation.json"
        with _Patch(STATE=state):
            out = rc.write_governor("20261024-000000", "report", 5, 2,
                                    "/tmp/report.json", scoped=True,
                                    alert_fn=lambda *a, **k: "posted")
        assert out["written"] is False
        assert not state.exists()
        assert not (state.parent / "repo_consolidation_alert.json").exists()


def test_governor_full_run_writes_gauge_and_alerts():
    calls = []
    with tempfile.TemporaryDirectory() as td:
        state = Path(td) / "repo_consolidation.json"
        with _Patch(STATE=state):
            out = rc.write_governor("20261024-000000", "report", 5, 2,
                                    "/tmp/report.json", scoped=False,
                                    alert_fn=lambda *a, **k: calls.append((a, k)) or "posted")
        assert out == {"written": True, "alert": True}
        data = json.loads(state.read_text())
        assert data["fleet_stranded"] == 5
        assert data["last_run"] == "20261024-000000"
        assert json.loads((state.parent / "repo_consolidation_alert.json").read_text())["stranded"] == 5
        assert calls and calls[0][1]["topic"] == "repo-consolidation"


def test_governor_zero_clears_alert():
    with tempfile.TemporaryDirectory() as td:
        state = Path(td) / "repo_consolidation.json"
        alert = state.parent / "repo_consolidation_alert.json"
        alert.write_text('{"stranded": 5}')
        with _Patch(STATE=state):
            out = rc.write_governor("20261024-000000", "report", 0, 0,
                                    "/tmp/report.json", scoped=False,
                                    alert_fn=lambda *a, **k: "posted")
        assert out == {"written": True, "alert": False}
        assert not alert.exists()


def test_archive_tag_is_idempotent_for_same_tip():
    ran = []
    with _Patch(_branch_tip=lambda o, r, b: "cafe1234",
                _ref_commit=lambda o, r, ref: "cafe1234",
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.archive_tag("o", "r", "feature/x") is True
    assert ran == []


def test_archive_tag_suffixes_when_branch_moved():
    tip = "deadbeefcafe"
    seen = {}

    def fake_ref(o, r, ref):
        seen[ref] = seen.get(ref, 0) + 1
        if ref.endswith("archive/feature-x"):
            return "oldtip0000"
        return None

    ran = []
    with _Patch(_branch_tip=lambda o, r, b: tip,
                _ref_commit=fake_ref,
                _run=lambda *a, **k: ran.append(a) or _Rc(0)):
        assert rc.archive_tag("o", "r", "feature/x") is True
    args = ran[0][0]
    assert "refs/tags/archive/feature-x-deadbeef" in " ".join(args)
    assert tip in " ".join(args)


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
