#!/usr/bin/env python3
"""Tests for managed_manifest (Phase L / L1)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import managed_manifest as mm  # noqa: E402


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _fixture(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root / "state/fleet/managed_files.json", json.dumps({
        "version": 1,
        "default_authority": "repo",
        "rules": [
            {"id": "engine", "kind": "dir", "repo_dir": "scripts/engine",
             "live_dir": "~/.hermes/bot", "include": ["*.py", "*.sh"],
             "recurse": False, "authority": "repo"},
            {"id": "skills", "kind": "dir", "repo_dir": "state/manager/skills",
             "live_dir": "~/.hermes/profiles/manager/skills",
             "include": ["**/*"], "recurse": True, "authority": "live"},
        ],
        "exempt": {"patterns": ["**/*.db", "**/attachments/**"]},
        "overrides": [
            {"id": "o", "repo_files": ["scripts/engine/special.py"],
             "authority": "live"},
        ],
    }))
    _write(root / "scripts/engine/zai_proxy.py")
    _write(root / "scripts/engine/gate.sh")
    _write(root / "scripts/engine/special.py")
    _write(root / "scripts/engine/notes.txt")
    _write(root / "state/manager/skills/devops/x/SKILL.md")
    _write(root / "state/manager/skills/boards/kanban.db")
    _write(root / "state/manager/skills/x/attachments/a.bin")
    return root


def test_expand_basics(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    got = {m.repo_path: m for m in mm.expand(man, root)}
    assert "scripts/engine/zai_proxy.py" in got
    assert got["scripts/engine/zai_proxy.py"].authority == "repo"
    assert got["scripts/engine/zai_proxy.py"].live_path.endswith(
        "/.hermes/bot/zai_proxy.py")
    assert "scripts/engine/gate.sh" in got
    assert "scripts/engine/notes.txt" not in got          # not in include
    assert "state/manager/skills/devops/x/SKILL.md" in got
    assert got["state/manager/skills/devops/x/SKILL.md"].authority == "live"


def test_exempt_never_expands(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    paths = {m.repo_path for m in mm.expand(man, root)}
    assert not any(p.endswith(".db") for p in paths)
    assert not any("attachments" in p for p in paths)


def test_override_authority(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    got = {m.repo_path: m for m in mm.expand(man, root)}
    assert got["scripts/engine/special.py"].authority == "live"


def test_validate_ok_and_bad(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    assert mm.validate(man) == []
    bad = json.loads(json.dumps(man))
    bad["rules"][0]["authority"] = "nonsense"
    bad["rules"].append({"id": "engine", "kind": "dir",
                         "repo_dir": "x", "live_dir": "y", "authority": "repo"})
    problems = mm.validate(bad)
    assert any("invalid authority" in p for p in problems)
    assert any("duplicate rule id" in p for p in problems)


def test_repo_relative_only(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    man["rules"][0]["repo_dir"] = "/etc"
    assert any("repo-relative" in p for p in mm.validate(man))


def test_real_manifest_valid():
    root = mm.repo_root()
    man = mm.load(root / "state/fleet/managed_files.json")
    assert mm.validate(man, root) == []
    entries = mm.expand(man, root)
    assert entries, "manifest expanded to nothing"
    assert any(m.rule_id == "engine-top" for m in entries)


# --- t_0abdbcbc: rendered_live / deleted_duplicates -------------------------
# The five chronic DRIFTED_LIVE_NEWER paths that blocked no_live_drift fleet-wide
# were all false positives: one superseded duplicate plus four role-rendered /
# service-refreshed state JSONs whose live form is structurally != the repo base.

def test_rendered_live_excluded_from_expansion(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    man["rules"].append({"id": "statefleet", "kind": "dir", "repo_dir": "state/fleet",
                         "live_dir": "~/.hermes/bot", "include": ["*.json"],
                         "recurse": False, "authority": "repo"})
    _write(root / "state/fleet/disk_guard.json", "{}")
    _write(root / "state/fleet/board_flags.json", "{}")
    man["rendered_live"] = {
        "comment": "rendered by role 24",
        "paths": ["state/fleet/disk_guard.json"],
        "writers": {"state/fleet/disk_guard.json": "roles/24-disk-reaper"},
    }
    got = {m.repo_path for m in mm.expand(man, root)}
    assert "state/fleet/disk_guard.json" not in got        # render: excluded
    assert "state/fleet/board_flags.json" in got           # byte copy: kept
    assert mm.validate(man, root) == []


def test_rendered_live_validation_catches_dangling(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    man["rendered_live"] = {
        "comment": "x",
        "paths": ["state/fleet/ghost.json"],       # not a repo file
        "writers": {"state/fleet/other.json": "role"},  # writer w/o path
    }
    problems = mm.validate(man, root)
    assert any("no such repo file" in p for p in problems)
    assert any("has no declared writer" in p for p in problems)
    assert any("writer for undeclared path" in p for p in problems)


def test_deleted_duplicates_must_be_absent(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    _write(root / "scripts/engine/gone.py")     # still present => invalid
    man["deleted_duplicates"] = {"comment": "y", "paths": ["scripts/engine/gone.py"]}
    assert any("path still present" in p for p in mm.validate(man, root))
    (root / "scripts/engine/gone.py").unlink()
    assert mm.validate(man, root) == []
    # and a deleted path is never expanded even though engine globs *.py
    assert "scripts/engine/gone.py" not in {m.repo_path for m in mm.expand(man, root)}


def test_file_kind_rule_maps_renamed_live_twin(tmp_path):
    """t_0abdbcbc: kind=file maps repo_path -> live_path directly, with ~ expansion.

    The real manifest uses this so ~/.hermes/bot/state_sync.py stays audited
    after its scripts/engine twin was deleted (a dir rule can only map
    same-named files)."""
    root = _fixture(tmp_path)
    _write(root / "scripts/sync/state_sync.py", "print('sync')\n")
    man = mm.load(root / "state/fleet/managed_files.json")
    man["rules"].append({"id": "state-sync-file", "kind": "file",
                         "repo_path": "scripts/sync/state_sync.py",
                         "live_path": "~/.hermes/bot/state_sync.py",
                         "authority": "repo"})
    got = {m.repo_path: m for m in mm.expand(man, root)}
    assert got["scripts/sync/state_sync.py"].live_path == str(
        Path.home() / ".hermes/bot/state_sync.py")
    assert got["scripts/sync/state_sync.py"].authority == "repo"
    assert got["scripts/sync/state_sync.py"].rule_id == "state-sync-file"
    assert mm.validate(man, root) == []


def test_file_kind_rule_tolerates_missing_repo_file(tmp_path):
    """A file rule whose repo file is absent expands to nothing (same
    tolerance as a dir rule over a missing dir) — e.g. before role 23 runs
    on a fresh node. It must not crash the audit."""
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    man["rules"].append({"id": "ghost-file", "kind": "file",
                         "repo_path": "scripts/sync/ghost.py",
                         "live_path": "~/.hermes/bot/ghost.py",
                         "authority": "repo"})
    assert "scripts/sync/ghost.py" not in {m.repo_path for m in mm.expand(man, root)}
    assert mm.validate(man, root) == []


def test_file_kind_validation_catches_bad_shapes(tmp_path):
    root = _fixture(tmp_path)
    man = mm.load(root / "state/fleet/managed_files.json")
    man["rules"].append({"id": "bad1", "kind": "file",
                         "repo_path": "/abs/not/relative.py",
                         "live_path": "~/.hermes/bot/x.py", "authority": "repo"})
    man["rules"].append({"id": "bad2", "kind": "file",
                         "repo_path": "ok.py",
                         "live_path": "relative/live.py", "authority": "repo"})
    man["rules"].append({"id": "bad3", "kind": "symlink",
                         "repo_path": "ok.py", "live_path": "/x", "authority": "repo"})
    problems = mm.validate(man, root)
    assert any("repo_path must be a repo-relative path" in p for p in problems)
    assert any("live_path must be absolute" in p for p in problems)
    assert any("only kind=dir|file" in p for p in problems)


def test_real_manifest_state_sync_stays_audited():
    """t_0abdbcbc regression guard: after deleting the scripts/engine twin,
    ~/.hermes/bot/state_sync.py (the CRED-H2 credential-redaction file) must
    STILL be covered — by a kind=file rule over scripts/sync/state_sync.py."""
    root = mm.repo_root()
    man = mm.load(root / "state/fleet/managed_files.json")
    got = {m.repo_path: m for m in mm.expand(man, root)}
    assert "scripts/sync/state_sync.py" in got
    assert got["scripts/sync/state_sync.py"].live_path == str(
        Path.home() / ".hermes/bot/state_sync.py")
    assert got["scripts/sync/state_sync.py"].rule_id == "state-sync-file"


def test_real_manifest_blocks_are_declared():
    """The 5 chronic false positives must stay declared (regression guard)."""
    root = mm.repo_root()
    man = mm.load(root / "state/fleet/managed_files.json")
    rendered = set(man.get("rendered_live", {}).get("paths") or [])
    deleted = set(man.get("deleted_duplicates", {}).get("paths") or [])
    for rel in ("state/fleet/disk_guard.json", "state/fleet/disk_offload.json",
                "state/fleet/profile_offload.json", "state/fleet/cn_holidays.json"):
        assert rel in rendered, f"{rel} must be declared rendered_live"
    assert "scripts/engine/state_sync.py" in deleted
    assert not (root / "scripts/engine/state_sync.py").exists()
    managed = {m.repo_path for m in mm.expand(man, root)}
    assert not (managed & rendered)
    assert not (managed & deleted)
